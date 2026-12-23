"""Grounded application follow-up draft candidates."""
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch

from services.tracking.follow_up_drafts import application_follow_up_draft, draft_follow_up_candidates


NOW = datetime(2026, 10, 8, 12, 0, tzinfo=timezone.utc)


class Store:
    def __init__(self, applications_by_profile):
        self.applications_by_profile = applications_by_profile

    def profile(self, profile_id):
        if profile_id not in self.applications_by_profile:
            raise LookupError(profile_id)
        return {"id": profile_id}

    def applications(self, profile_id=None):
        return list(self.applications_by_profile.get(profile_id, []))


def application(application_id="app-1", profile_id="p1", *, title="Network Admin",
                company="Example Co", created_at="2026-10-01T00:00:00Z",
                state="PREPARED"):
    return {"id": application_id, "profile_id": profile_id, "job_id": "job-1",
            "title": title, "company": company, "created_at": created_at,
            "state": state}


def status(status="APPLIED", attribution="USER_REPORTED", at=None, sequence=1):
    return {"type": "status", "status": status, "attribution": attribution,
            "timestamp": (at or NOW - timedelta(days=10)).isoformat(),
            "sequence": sequence}


class FollowUpDraftTests(unittest.TestCase):
    def setUp(self):
        self.store = Store({"p1": [application()], "p2": [application("app-2", "p2")]})
        self.history = {"app-1": {"history": [status()]},
                        "app-2": {"history": [status()]}}

    def run_drafts(self, profile_id="p1", quiet_days=7, now=NOW):
        with patch("services.tracking.follow_up_drafts.list_application_tracking",
                   side_effect=lambda store, profile, ids: {
                       app_id: self.history.get(app_id, {"history": []})
                       for app_id in ids}):
            return draft_follow_up_candidates(self.store, profile_id, quiet_days, now=now)

    def test_includes_user_reported_applied_status_and_explicit_not_verified_drafts(self):
        result = self.run_drafts()
        self.assertEqual(result["quiet_days"], 7)
        self.assertEqual(len(result["candidates"]), 1)
        candidate = result["candidates"][0]
        self.assertEqual(set(candidate), {
            "application_id", "job_id", "job_title", "company", "days_quiet",
            "reported_at", "attribution", "verified", "email_subject",
            "email_body", "dm_body", "character_limits"})
        self.assertEqual(candidate["application_id"], "app-1")
        self.assertEqual(candidate["job_id"], "job-1")
        self.assertEqual(candidate["reported_at"], (NOW - timedelta(days=10)).isoformat())
        self.assertEqual(candidate["attribution"], "USER_REPORTED")
        self.assertIs(candidate["verified"], False)
        self.assertEqual(candidate["character_limits"], {
            "subject": 120, "email_body": 500, "dm_body": 280})
        self.assertTrue(candidate["email_subject"])
        self.assertTrue(candidate["email_body"])
        self.assertTrue(candidate["dm_body"])

    def test_accepts_external_user_report_and_excludes_unattributed_status(self):
        self.history["app-1"] = {"history": [status(attribution="EXTERNAL_USER_REPORTED")]}
        self.assertEqual(self.run_drafts()["candidates"][0]["attribution"],
                         "EXTERNAL_USER_REPORTED")
        self.history["app-1"] = {"history": [status(attribution="AUTOMATION") ]}
        self.assertEqual(self.run_drafts()["candidates"], [])

    def test_external_report_applied_at_drives_quiet_age_when_linked_by_sequence(self):
        applied_at = NOW - timedelta(days=10)
        self.history["app-1"] = {"history": [
            {"type": "external_application", "sequence": 1,
             "applied_at": applied_at.isoformat(), "timestamp": applied_at.isoformat()},
            status(attribution="EXTERNAL_USER_REPORTED", at=NOW - timedelta(days=1),
                   sequence=2),
        ]}

        candidate = self.run_drafts(quiet_days=7)["candidates"][0]

        self.assertEqual(candidate["days_quiet"], 10)
        self.assertEqual(candidate["reported_at"], applied_at.isoformat())

    def test_malformed_linked_external_applied_at_fails_closed(self):
        self.history["app-1"] = {"history": [
            {"type": "external_application", "sequence": 1,
             "applied_at": "not-a-date", "timestamp": (NOW - timedelta(days=10)).isoformat()},
            status(attribution="EXTERNAL_USER_REPORTED", at=NOW - timedelta(days=10),
                   sequence=2),
        ]}

        self.assertEqual(self.run_drafts(quiet_days=7)["candidates"], [])

    def test_future_linked_external_applied_at_is_not_quiet(self):
        self.history["app-1"] = {"history": [
            {"type": "external_application", "sequence": 1,
             "applied_at": (NOW + timedelta(days=1)).isoformat(),
             "timestamp": (NOW - timedelta(days=10)).isoformat()},
            status(attribution="EXTERNAL_USER_REPORTED", at=NOW - timedelta(days=10),
                   sequence=2),
        ]}

        self.assertEqual(self.run_drafts(quiet_days=7)["candidates"], [])

    def test_unlinked_external_report_does_not_override_status_timestamp(self):
        self.history["app-1"] = {"history": [
            {"type": "external_application", "sequence": 1,
             "applied_at": (NOW - timedelta(days=30)).isoformat(),
             "timestamp": (NOW - timedelta(days=30)).isoformat()},
            status(attribution="EXTERNAL_USER_REPORTED", at=NOW - timedelta(days=1),
                   sequence=3),
        ]}

        self.assertEqual(self.run_drafts(quiet_days=7)["candidates"], [])

    def test_quiet_period_boundary_is_inclusive_and_future_status_is_excluded(self):
        self.history["app-1"] = {"history": [status(at=NOW - timedelta(days=7))]}
        self.assertEqual(len(self.run_drafts(quiet_days=7)["candidates"]), 1)
        self.history["app-1"] = {"history": [status(at=NOW + timedelta(seconds=1))]}
        self.assertEqual(self.run_drafts(quiet_days=1)["candidates"], [])

    def test_latest_pipeline_status_controls_eligibility_and_notes_do_not(self):
        old = status(at=NOW - timedelta(days=30), sequence=1)
        self.history["app-1"] = {"history": [old,
            {"type": "note", "sequence": 2, "timestamp": NOW.isoformat()},
            status("INTERVIEW", sequence=3, at=NOW - timedelta(days=9))]}
        self.assertEqual(self.run_drafts()["candidates"], [])

    def test_automation_lifecycle_state_without_user_reported_status_does_not_qualify(self):
        self.store.applications_by_profile["p1"] = [application(state="EXTERNALLY_APPLIED")]
        self.history["app-1"] = {"history": []}
        self.assertEqual(self.run_drafts()["candidates"], [])

    def test_profiles_are_isolated(self):
        with patch("services.tracking.follow_up_drafts.list_application_tracking",
                   return_value={"app-2": {"history": [status()]}}) as tracking:
            result = draft_follow_up_candidates(self.store, "p2", 7, now=NOW)
        self.assertEqual([row["application_id"] for row in result["candidates"]], ["app-2"])
        tracking.assert_called_once_with(self.store, "p2", ["app-2"])

    def test_rejects_bad_quiet_period_and_clock_values(self):
        for quiet_days in (0, 91, True, 1.5, "7", None):
            with self.subTest(quiet_days=quiet_days), self.assertRaises(ValueError):
                self.run_drafts(quiet_days=quiet_days)
        for now in ("2026-10-08T12:00:00Z", datetime(2026, 10, 8)):
            with self.subTest(now=now), self.assertRaises(ValueError):
                self.run_drafts(now=now)

    def test_scrubs_handles_without_requiring_a_separator_in_both_dynamic_fields(self):
        prefixes = (" ", "-", "+", ".", ":", "(", "[", "/", "Contact", "担当")
        outputs = ("job_title", "company", "email_subject", "email_body", "dm_body")
        for field in ("title", "company"):
            for prefix in prefixes:
                with self.subTest(field=field, prefix=prefix):
                    self.store.applications_by_profile["p1"] = [application(
                        **{field: f"Systems {prefix}@Recruiter_42"})]
                    candidate = self.run_drafts()["candidates"][0]
                    for output in outputs:
                        self.assertNotIn("@Recruiter_42", candidate[output], output)
                    scrubbed_field = "job_title" if field == "title" else "company"
                    self.assertIn("[redacted]", candidate[scrubbed_field])

    def test_contact_token_order_preserves_clean_role_text_and_removes_full_addresses(self):
        title = "C++ / .NET Engineer"
        company = "Example + Partners - Tech"
        self.store.applications_by_profile["p1"] = [application(
            title=title, company=company)]
        candidate = self.run_drafts()["candidates"][0]
        self.assertEqual(candidate["job_title"], title)
        self.assertEqual(candidate["company"], company)
        self.assertIn(title, candidate["email_body"])
        self.assertIn(company, candidate["dm_body"])

        self.store.applications_by_profile["p1"] = [application(
            title=title + " alice+tag@example.test",
            company=company + " https://example.test/@Recruiter_42")]
        candidate = self.run_drafts()["candidates"][0]
        for output in ("job_title", "company", "email_subject", "email_body", "dm_body"):
            for contact in ("alice+tag", "example.test", "@Recruiter_42"):
                self.assertNotIn(contact, candidate[output], output)
        self.assertIn(title, candidate["job_title"])
        self.assertIn(company, candidate["company"])


    def assert_contact_scrubbed(self, contact, fragments):
        outputs = ("job_title", "company", "email_subject", "email_body", "dm_body")
        for field in ("title", "company"):
            with self.subTest(field=field, contact=contact):
                original = application(**{field: f"Systems {contact} role"})
                self.store.applications_by_profile["p1"] = [original]
                snapshot = dict(original)
                candidate = self.run_drafts()["candidates"][0]
                scrubbed_field = "job_title" if field == "title" else "company"
                self.assertEqual(candidate[scrubbed_field], "Systems [redacted] role")
                for output in outputs:
                    for fragment in (contact, *fragments):
                        self.assertNotIn(fragment, candidate[output], output)
                self.assertLessEqual(len(candidate["email_subject"]), 120)
                self.assertLessEqual(len(candidate["email_body"]), 500)
                self.assertLessEqual(len(candidate["dm_body"]), 280)
                self.assertEqual(original, snapshot)

    def test_scrubs_attached_phone_extensions_and_unicode_dash_separators(self):
        contacts = (
            "5555551212x123",
            "555-555-1212x123",
            "5555551212ext123",
            "(555)555-1212x123",
            "1 (555) 010-0199x123",
            "555-555-1212 EXT. 123",
            "555-555-1212 extension123",
            "555-555-1212#123",
            "+1\u2011555\u2011010\u20110199",
            "+1\u2013555\u2013010\u20130199",
            "+1\u2011555\u2011010\u20110199 ext. 42",
            "+1\u2212555\u2212010\u22120199x42",
            "\uff0b\uff11\uff08\uff15\uff15\uff15\uff09\uff10\uff11\uff10\uff0d\uff10\uff11\uff19\uff19",
            "\uff0b\uff11\uff08\uff15\uff15\uff15\uff09\uff10\uff11\uff10\uff0d\uff10\uff11\uff19\uff19\uff58\uff11\uff12\uff13",
        )
        for contact in contacts:
            self.assert_contact_scrubbed(contact, ("555", "1212", "0199"))

    def test_scrubs_whole_unicode_email_and_handle_tokens_without_fragments(self):
        contacts = (
            ("\u62db\u8058@\u4f8b\u5b50.\u516c\u53f8", ("\u62db\u8058", "\u4f8b\u5b50", "\u516c\u53f8")),
            ("candidate@example.c\u00f8m", ("candidate", "example.c", "\u00f8m")),
            ("caf\u00e9@example.test", ("caf\u00e9", "example.test")),
            ("cafe\u0301@example.test", ("cafe", "\u0301", "example.test")),
            ("@\u63a1\u7528\u62c5\u5f53", ("\u63a1\u7528\u62c5\u5f53",)),
            ("Contact@\u62db\u8058", ("Contact", "\u62db\u8058")),
            ("@recrute\u0301", ("recrute", "\u0301")),
            ("\u62db\u8058\uff20\u4f8b\u5b50.\u516c\u53f8", ("\u62db\u8058", "\u4f8b\u5b50")),
            ("\uff20\u63a1\u7528\u62c5\u5f53", ("\u63a1\u7528\u62c5\u5f53",)),
            ("https://example.test/@recruiter;private", ("example.test", "recruiter", "private")),
        )
        for contact, fragments in contacts:
            self.assert_contact_scrubbed(contact, fragments)

    def test_expanded_scrubbing_preserves_role_text_and_short_nonphone_numbers(self):
        for title in (
                "C++ / .NET Engineer",
                "Build 404x1234",
                "\uff23\uff0b\uff0b / .\uff2e\uff25\uff34 Engineer",
                "Build 12-34-56 ext.123456"):
            with self.subTest(title=title):
                company = "Example + Partners - Tech"
                self.store.applications_by_profile["p1"] = [application(
                    title=title, company=company)]
                candidate = self.run_drafts()["candidates"][0]
                self.assertEqual(candidate["job_title"], title)
                self.assertEqual(candidate["company"], company)
                self.assertIn(title, candidate["email_body"])
                self.assertIn(company, candidate["dm_body"])

    def test_scrubs_contacts_from_dynamic_job_metadata_and_caps_all_drafts(self):
        self.store.applications_by_profile["p1"] = [application(
            title="Architect " + "x" * 160 + " alice@example.com https://secret.example/app @recruiter 555-555-1212",
            company="C" * 220)]
        result = self.run_drafts()
        candidate = result["candidates"][0]
        self.assertLessEqual(len(candidate["email_subject"]), 120)
        self.assertLessEqual(len(candidate["email_body"]), 500)
        self.assertLessEqual(len(candidate["dm_body"]), 280)
        for field in ("job_title", "company", "email_subject", "email_body", "dm_body"):
            value = candidate[field]
            self.assertNotIn("alice@example.com", value)
            self.assertNotIn("secret.example", value)
            self.assertNotIn("@recruiter", value)
            self.assertNotIn("555-555-1212", value)


if __name__ == "__main__":
    unittest.main()


class FollowUpDraftIdentityTests(unittest.TestCase):
    def draft(self, *, now, sequence=1):
        store = Store({"p1": [application()]})
        history = [status(sequence=sequence)]
        with patch("services.tracking.follow_up_drafts.list_application_tracking",
                   side_effect=lambda store, profile, ids: {app_id: {"history": history} for app_id in ids}):
            return application_follow_up_draft(store, "p1", application(), now=now)

    def test_identity_is_stable_as_time_passes_and_has_no_quiet_days_dependence(self):
        early = self.draft(now=NOW)
        later = self.draft(now=NOW + timedelta(days=30))
        self.assertIsNotNone(early)
        self.assertEqual(early[2], later[2])
        self.assertNotEqual(early[0]["days_quiet"], later[0]["days_quiet"])

    def test_identity_changes_with_the_bound_status_event(self):
        first = self.draft(now=NOW, sequence=1)
        second = self.draft(now=NOW, sequence=2)
        self.assertNotEqual(first[2], second[2])
        self.assertEqual(first[1], 1)
        self.assertEqual(second[1], 2)

    def test_identity_differs_when_truncated_draft_text_is_identical(self):
        # Titles that differ only after the subject/body truncation point, and
        # companies that differ, must not share a content-addressed draft ID.
        long_a = "Engineer " + "x" * 470 + "A"
        long_b = "Engineer " + "x" * 470 + "B"
        store = Store({"p1": [application(title=long_a, company="Company A"),
                              application(title=long_b, company="Company B")]})
        history = [status()]
        with patch("services.tracking.follow_up_drafts.list_application_tracking",
                   side_effect=lambda store, profile, ids: {app_id: {"history": history} for app_id in ids}):
            first = application_follow_up_draft(store, "p1", application(title=long_a, company="Company A"), now=NOW)
            second = application_follow_up_draft(store, "p1", application(title=long_b, company="Company B"), now=NOW)
            same_company = application_follow_up_draft(store, "p1", application(title=long_b, company="Company A"), now=NOW)
        self.assertEqual(first[0]["email_subject"], second[0]["email_subject"])
        self.assertNotEqual(first[2], second[2])
        self.assertNotEqual(first[2], same_company[2])

    def test_non_applied_status_yields_no_draft(self):
        store = Store({"p1": [application()]})
        history = [{"type": "status", "status": "INTERVIEW", "attribution": "USER_REPORTED",
                    "timestamp": NOW.isoformat(), "sequence": 1}]
        with patch("services.tracking.follow_up_drafts.list_application_tracking",
                   side_effect=lambda store, profile, ids: {app_id: {"history": history} for app_id in ids}):
            self.assertIsNone(application_follow_up_draft(store, "p1", application(), now=NOW))
