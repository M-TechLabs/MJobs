import base64
import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from packages.domain.profile import ContactDetails, JobPreferences
from packages.persistence.profile_restore import apply_profile_restore
from packages.persistence.store import Store
from services.career_profile.story_bank import create_story
from services.data_export import export_profile_backup, export_profile_json
from services.documents.uploads import save_resume
from services.profile_restore import (
    MAX_IMPORT_BYTES,
    MAX_IMPORT_NODES,
    MAX_IMPORT_ROWS,
    ProfileRestoreError,
    build_restore_plan,
    preview_profile_restore,
)


def _identity(*parts):
    encoded = json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _file_record(identifier, file_format, content):
    return {
        "id": identifier,
        "format": file_format,
        "size_bytes": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
        "content_base64": base64.b64encode(content).decode("ascii"),
    }


def _payload():
    profile_id = "source-profile"
    current_version = "v-current"
    contents = b"synthetic uploaded resume"
    generated = b"synthetic generated text"
    upload_id = _identity("uploaded-resume", profile_id, hashlib.sha256(contents).hexdigest())
    profile = {
        "id": profile_id,
        "name": "Synthetic Person",
        "email": "person@example.test",
        "version": current_version,
    }
    current_snapshot = {
        "id": _identity(profile_id, current_version),
        "version": current_version,
        "contact": {
            "name": profile["name"],
            "email": profile["email"],
            "contact": {"first_name": "Synthetic", "last_name": "Person"},
            "preferences": {
                "company_discovery": {"company_discovery_enabled": True},
                "application_route_preference": "PREFER_VERIFIED",
                "sensitive_answer_policies": {
                    "RACE_ETHNICITY": {
                        "mode": "USE_CONFIGURED_RESPONSE", "response": "PRIVATE ANSWER",
                    },
                },
            },
        },
        "answers": [{
            "id": "answer-1", "question": "Work authorization?", "text": "Yes",
            "source": "user", "verified": True, "user_approved": True, "confidence": 100,
        }],
    }
    return {
        "schema_version": 2,
        "export_type": "profile_backup",
        "profile_id": profile_id,
        "profile": profile,
        "profile_versions": [current_snapshot],
        "facts": [{
            "id": _identity(profile_id, current_version, "fact-1"), "version": current_version,
            "fact_id": "fact-1", "kind": "skill", "text": "Python",
            "source": "resume extraction", "verified": True, "user_approved": True,
            "confidence": 95,
        }],
        "uploaded_resumes": [{
            "id": upload_id, "filename": "resume.pdf", "format": "pdf",
            "media_type": "application/pdf", "size_bytes": len(contents),
            "sha256": hashlib.sha256(contents).hexdigest(), "status": "READY",
            "created_at": "2026-10-11T12:00:00Z",
        }],
        "resume_revisions": [{
            "id": _identity("resume-revision", profile_id, "series-1", upload_id),
            "upload_id": upload_id,
            "series_id": "series-1", "label": "Base", "version": 1,
            "document_kind": "BASE_RESUME",
        }],
        "document_files": [
            _file_record(upload_id, "pdf", contents),
            _file_record("generated-doc-1", "txt", generated),
        ],
        "documents": [{
            "id": "generated-doc-1", "application_id": "application-1", "kind": "resume",
            "version": 1, "profile_version": current_version, "fact_ids": [],
            "sha256": {"txt": hashlib.sha256(generated).hexdigest()},
            "template": "fixture-v1", "created_at": "2026-10-11T12:00:00Z",
            "generation_model": "deterministic-fixture-v1",
        }],
        "settings": {"search_profiles": [{
            "id": "search-1", "name": "Remote roles", "enabled": True,
            "criteria": {"remote_only": True, "scheduler": {"enabled": True}},
            "source_ids": ["source-1"],
        }]},
        "jobs": [{
            "id": "private-job", "company": "Synthetic Employer", "requisition": "req-1",
            "title": "Synthetic Role", "description": "Synthetic public job description",
            "skills": ["Python"], "location": "Remote", "remote_type": "REMOTE_US",
            "application_url": "https://jobs.example.test/apply/req-1",
            "match_score": 90, "application_state": "PREPARED",
        }],
        "application_routes": [{
            "id": "route-1", "job_id": "private-job", "company_id": "company-1",
            "provider": "fixture", "tenant": "synthetic", "requisition": "req-1",
            "url": "https://jobs.example.test/apply/req-1",
        }],
        "job_matches": [],
        "applications": [{
            "id": "application-1", "job_id": "private-job", "title": "Synthetic Role",
            "company": "Synthetic Employer", "state": "PREPARED", "target": "MOCK",
            "provider": "fixture", "application_url": "https://jobs.example.test/apply/req-1",
            "created_at": "2026-10-11T12:00:00Z", "submitted_at": None,
        }],
        "application_tracking": [],
        "application_route_choices": [],
        "attempts": [],
        "provider_credentials": [{"secret": "must never be copied"}],
    }


def _versioned_fact_backup(fact_counts, *, fact_text="SQL"):
    """A valid bounded backup whose restored active copy consumes extra capacity."""
    profile_id = "bounded-source"
    preferences = JobPreferences().model_dump()
    preferences["company_discovery"]["company_discovery_enabled"] = False
    preferences["application_route_preference"] = "USER_CHOICE"
    preferences["sensitive_answer_policies"] = {
        category: {"mode": "ALWAYS_REQUIRE_REVIEW", "response": None}
        for category in ("RACE_ETHNICITY", "RELIGION", "SEX_GENDER", "DISABILITY",
                         "VETERAN_STATUS", "OTHER_VOLUNTARY_DEMOGRAPHIC")
    }
    contact = {"name": "Synthetic Bounds", "email": "bounds@example.invalid",
               "contact": ContactDetails().model_dump(), "preferences": preferences}
    payload = {
        "schema_version": 2, "export_type": "profile_backup", "profile_id": profile_id,
        "profile": {"id": profile_id, "name": contact["name"], "email": contact["email"],
                    "version": "v0"},
        "profile_versions": [], "facts": [],
        "settings": {"search_profiles": [], "ai_task_settings": [],
                     "ai_cost_policy": [], "answer_confidence_policy": []},
    }
    for section in (
        "jobs", "application_routes", "job_matches", "applications", "application_tracking",
        "application_route_choices",
        "documents", "attempts", "career_stories", "resume_workspace_revisions", "interview_prep_packs",
        "ai_evaluation_runs", "ai_job_evaluations", "ai_document_reviews", "source_candidates",
        "source_candidate_reviews", "resume_revisions", "uploaded_resumes",
        "company_discovery_requests", "company_discovery_history", "document_files",
    ):
        payload[section] = []
    for ordinal, fact_count in enumerate(fact_counts):
        version = f"v{ordinal}"
        payload["profile_versions"].append({
            "id": _identity(profile_id, version), "version": version,
            "contact": copy.deepcopy(contact), "answers": [],
        })
        for number in range(fact_count):
            fact_id = f"f{number}"
            payload["facts"].append({
                "id": _identity(profile_id, version, fact_id), "version": version,
                "fact_id": fact_id, "kind": "skill", "text": fact_text, "source": "Synthetic",
                "verified": True, "user_approved": True, "confidence": 95,
            })
    return payload


def _json_node_count(value):
    if isinstance(value, dict):
        return 1 + sum(_json_node_count(nested) for nested in value.values())
    if isinstance(value, list):
        return 1 + sum(_json_node_count(nested) for nested in value)
    return 1


class ProfileRestoreTests(unittest.TestCase):
    def test_capacity_accounts_for_persisted_float_serialization(self):
        for section in ("job_matches", "answer_confidence_policy"):
            with self.subTest(section=section), tempfile.TemporaryDirectory(
                    prefix="restore-float-capacity-") as directory:
                payload = _versioned_fact_backup([0, 0])
                if section == "job_matches":
                    for number in range(8):
                        job_id, route_id = f"job-{number}", f"route-{number}"
                        url = f"https://jobs.example.invalid/{number}"
                        payload["jobs"].append({
                            "id": job_id, "company": "Synthetic Employer",
                            "requisition": str(number), "title": "Engineer",
                            "description": "", "skills": [], "location": "Remote",
                            "remote_type": "REMOTE", "application_url": url,
                            "match_score": 0, "application_state": None,
                        })
                        payload["application_routes"].append({
                            "id": route_id, "job_id": job_id, "company_id": "company",
                            "provider": "manual", "tenant": "", "requisition": str(number),
                            "url": url,
                        })
                        payload["job_matches"].append({
                            "id": f"match-{number}", "job_id": job_id,
                            "profile_version": "v1", "score": 0,
                            "missing": [], "components": {},
                        })
                else:
                    payload["settings"][section] = [{
                        "id": "confidence-policy", "minimum_saved_answer_confidence": 80,
                        "minimum_question_match_confidence": 1,
                        "updated_at": "2026-11-09T00:00:00+00:00",
                    }]
                original = copy.deepcopy(payload)
                root = Path(directory)
                profile_id = "t" * 128
                stores = []
                try:
                    # Measure the real persisted/exported representation, so
                    # the boundary is independent of the planner's projection.
                    for name in ("measured", "accepted"):
                        store = Store(f"sqlite:///{(root / (name + '.db')).as_posix()}")
                        stores.append(store)
                        store.migrate()
                        store.bind_workspace_mode("FIXTURE")
                    plan = build_restore_plan(payload, profile_id)
                    apply_profile_restore(stores[0], plan, root, "measure-float-capacity")
                    exported = export_profile_json(stores[0], profile_id, output_dir=root)
                    persisted = json.loads(exported)
                    if section == "job_matches":
                        self.assertTrue(all(type(row["score"]) is float
                                            for row in persisted[section]))
                    else:
                        self.assertIs(type(persisted["settings"][section][0][
                            "minimum_question_match_confidence"]), float)
                    required_bytes = len(exported.encode("utf-8"))
                    self.assertLess(len(json.dumps(payload).encode("utf-8")),
                                    required_bytes - 1)
                    with patch("services.profile_restore.MAX_IMPORT_BYTES", required_bytes - 1):
                        for operation in (preview_profile_restore,
                                          lambda value: build_restore_plan(value, profile_id)):
                            with self.subTest(operation=operation.__name__):
                                with self.assertRaises(ProfileRestoreError) as caught:
                                    operation(payload)
                                self.assertEqual(caught.exception.code, "RESTORE_LIMIT_EXCEEDED")
                    # At the admitted neighboring boundary, both export formats
                    # remain usable after an actual fresh restore.
                    with patch("services.profile_restore.MAX_IMPORT_BYTES", required_bytes), \
                            patch("services.data_export.MAX_EXPORT_BYTES", required_bytes):
                        preview_profile_restore(payload)
                        accepted = build_restore_plan(payload, profile_id)
                        apply_profile_restore(stores[1], accepted, root, "accept-float-capacity")
                        self.assertEqual(export_profile_json(
                            stores[1], profile_id, output_dir=root), exported)
                        export_profile_backup(stores[1], profile_id, output_dir=root)
                    self.assertEqual(payload, original)
                finally:
                    for store in stores:
                        store.engine.dispose()

    def test_preview_and_plan_reserve_capacity_for_new_active_snapshot_and_facts(self):
        cases = {
            "fact_row_expansion": ([200, 9700], "SQL"),
            "node_expansion": ([200] * 47, "SQL"),
            "byte_expansion": ([200, 200], "x" * 9000),
        }
        for name, (fact_counts, fact_text) in cases.items():
            with self.subTest(case=name):
                payload = _versioned_fact_backup(fact_counts, fact_text=fact_text)
                original = copy.deepcopy(payload)
                # These requests fit the existing input bounds. The rejected
                # expansion is caused by preserving history plus a new active copy.
                self.assertLess(len(payload["facts"]), MAX_IMPORT_ROWS)
                self.assertLess(_json_node_count(payload), MAX_IMPORT_NODES)
                self.assertLess(len(json.dumps(payload).encode("utf-8")), MAX_IMPORT_BYTES)
                for operation in (preview_profile_restore,
                                  lambda value: build_restore_plan(value, "bounded-restored")):
                    with self.subTest(operation=operation.__name__):
                        with self.assertRaises(ProfileRestoreError) as caught:
                            operation(payload)
                        self.assertEqual(caught.exception.code, "RESTORE_LIMIT_EXCEEDED")
                self.assertEqual(payload, original)

    def test_near_limit_history_with_room_for_active_snapshot_remains_accepted(self):
        payload = _versioned_fact_backup([200] * 46)
        original = copy.deepcopy(payload)
        preview = preview_profile_restore(payload)
        plan = build_restore_plan(payload, "bounded-restored")
        self.assertEqual(preview["counts"]["facts"], 200)
        self.assertEqual(len(plan["history"]["profile_versions"]), 46)
        self.assertEqual(len(plan["history"]["profile_facts"]), 9200)
        self.assertEqual(len(plan["profile"]["facts"]), 200)
        self.assertEqual(payload, original)

    def test_discovery_history_requires_bounded_allowlisted_snapshot_and_safe_references(self):
        payload = _payload()
        snapshot = {
            "kind": "company_discovery_request", "source_identity": "historical-request-1",
            "schema_version": 1, "created_at": "2026-10-11T00:00:00Z",
            "payload": {
                "historical_refs": {"profile_id": "source-profile", "company_id": "company-1",
                                    "company_source_id": "old-source", "candidate_id": "old-candidate",
                                    "trigger_job_id": "private-job"},
                "target_job_id": "private-job", "target_company_id": "company-1",
                "state": "QUEUED", "reasons": ["HIGH_MATCH_JOB"], "highest_match_score": 81.0,
                "created_at": "2026-10-11T00:00:00Z", "last_seen_at": "2026-10-12T00:00:00Z",
                "revision": 3, "selected_website": "https://jobs.example.test/careers",
                "reference_status": "LINKED", "metadata_status": "COMPLETE",
                "authorization_required": True,
            },
        }
        payload["company_discovery_history"] = [copy.deepcopy(snapshot)]
        preview = preview_profile_restore(payload)
        plan = build_restore_plan(payload, "new-profile")
        self.assertEqual(preview["counts"]["company_discovery_history"], 1)
        self.assertNotIn("company_discovery_history", preview["omitted_sections"])
        recovered = plan["history"]["company_discovery_history"][0]
        self.assertEqual(recovered["source_identity"], "historical-request-1")
        self.assertTrue(recovered["payload"]["authorization_required"])
        self.assertEqual(recovered["payload"]["target_job_id"], "private-job")

        legacy = _payload()
        legacy["company_discovery_requests"] = [{
            "id": "legacy-request", "state": "QUEUED", "reasons": ["LEGACY"],
            "created_at": "", "last_seen_at": "", "revision": 1,
        }]
        legacy_preview = preview_profile_restore(legacy)
        self.assertIn("COMPANY_DISCOVERY_HISTORY_ARCHIVED", legacy_preview["warnings"])
        self.assertIn("DISCOVERY_HISTORY_REFERENCES_INCOMPLETE", legacy_preview["warnings"])
        self.assertIn("DISCOVERY_HISTORY_METADATA_PARTIAL", legacy_preview["warnings"])

        malformed = copy.deepcopy(payload)
        malformed["company_discovery_history"][0]["schema_version"] = 2
        with self.assertRaises(ProfileRestoreError):
            preview_profile_restore(malformed)
        malformed_boolean_version = copy.deepcopy(payload)
        malformed_boolean_version["company_discovery_history"][0]["schema_version"] = True
        with self.assertRaises(ProfileRestoreError):
            preview_profile_restore(malformed_boolean_version)
        oversized = copy.deepcopy(payload)
        oversized["company_discovery_history"][0]["payload"]["reasons"] = ["oversized"] * 51
        with self.assertRaises(ProfileRestoreError):
            preview_profile_restore(oversized)
        private_field = copy.deepcopy(payload)
        private_field["company_discovery_history"][0]["payload"]["authorization"] = "USER_CONFIRMED"
        with self.assertRaises(ProfileRestoreError):
            preview_profile_restore(private_field)
        duplicate = copy.deepcopy(payload)
        duplicate["company_discovery_history"].append(copy.deepcopy(snapshot))
        with self.assertRaises(ProfileRestoreError):
            build_restore_plan(duplicate, "duplicate-profile")

    def test_real_profile_backup_export_round_trips_with_large_uploaded_resume(self):
        with tempfile.TemporaryDirectory(prefix="profile-restore-roundtrip-") as temporary:
            root = Path(temporary)
            store = Store(f"sqlite:///{(root / 'profile.db').as_posix()}")
            store.migrate()
            store.save_profile({
                "id": "real-source-profile", "name": "Real Synthetic Person",
                "email": "real@example.test",
                "facts": [{
                    "id": "real-fact", "text": "Linux administration", "source": "user",
                    "verified": True, "user_approved": True, "confidence": 99.0,
                    "kind": "skill",
                }],
                "answers": [{
                    "id": "real-answer", "text": "Synthetic response", "source": "user",
                    "verified": True, "user_approved": True, "confidence": 100.0,
                    "question": "Synthetic question?",
                }],
            })
            create_story(store, "real-source-profile", {
                "kind": "STAR_STORY", "title": "Synthetic story",
                "text": "A synthetic user reviewed achievement.", "fact_ids": ["real-fact"],
                "tags": [], "allowed_uses": [],
            })
            content = (b"Synthetic resume content for import.\n" * 2400)
            save_resume(store, root / "files", "real-source-profile", "source.txt",
                        "text/plain", content)
            try:
                backup = export_profile_backup(store, "real-source-profile", output_dir=root / "files")
                self.assertNotIn("profile_id", backup["profile_versions"][0])
                self.assertNotIn("profile_id", backup["facts"][0])
                self.assertNotIn("profile_id", backup["resume_revisions"][0])
                self.assertNotIn("profile_id", backup["career_stories"][0])
                preview = preview_profile_restore(backup)
                plan = build_restore_plan(backup, "real-restored-profile")
                self.assertEqual(preview["counts"]["facts"], 1)
                self.assertEqual(preview["counts"]["answers"], 1)
                self.assertEqual(preview["counts"]["uploaded_files"], 1)
                self.assertEqual(plan["uploaded_files"][0]["content"], content)
                self.assertFalse(plan["profile"]["facts"][0]["verified"])
            finally:
                store.engine.dispose()

    def test_receipt_attribution_is_export_only_and_cannot_restore_verified_evidence(self):
        payload = _payload()
        payload["applications"][0]["receipt_attribution"] = "reported by you"
        plan = build_restore_plan(payload, "restored-profile")
        self.assertNotIn("receipt_attribution", plan["history"]["applications"][0])
        payload["applications"][0]["receipt_attribution"] = "verified"
        with self.assertRaises(ProfileRestoreError):
            preview_profile_restore(payload)

    def test_preview_is_value_free_bounded_and_reports_fixed_sections(self):
        payload = _payload()

        result = preview_profile_restore(payload)
        json_result = preview_profile_restore(json.dumps(payload))

        self.assertEqual(result["source_profile"], {
            "name": "Synthetic Person", "email": "person@example.test",
        })
        self.assertEqual(result["counts"], {
            "facts": 1, "answers": 1, "uploaded_files": 1,
            "generated_documents": 1, "jobs": 1, "applications": 1,
            "application_tracking": 0,
            "search_profiles": 1, "ai_task_settings": 0,
            "company_discovery_history": 0,
            "resume_outcome_bindings": 0, "resume_outcome_events": 0,
        })
        self.assertIn("IMPORTED_FACTS_REQUIRE_REVIEW", result["warnings"])
        self.assertIn("SEARCH_PROFILES_DISABLED", result["warnings"])
        self.assertNotIn("job_history", result["omitted_sections"])
        self.assertIn("provider_credentials", result["omitted_sections"])
        self.assertIn("application_attempt_execution_steps", result["omitted_sections"])
        self.assertIn("application_submission_traces_and_confirmations", result["omitted_sections"])
        self.assertIn("document_generation_context", result["omitted_sections"])
        self.assertEqual(len(result["fingerprint"]), 64)
        self.assertEqual(json_result["fingerprint"], result["fingerprint"])
        rendered = json.dumps(result, sort_keys=True)
        for secret in ("Python", "PRIVATE ANSWER", "private-job", "must never be copied"):
            self.assertNotIn(secret, rendered)
        self.assertEqual(result["fingerprint"], preview_profile_restore(payload)["fingerprint"])

    def test_restore_plan_normalizes_profile_resets_verification_and_disables_automation(self):
        plan = build_restore_plan(_payload(), "restored-profile")

        profile = plan["profile"]
        self.assertEqual(profile["id"], "restored-profile")
        self.assertEqual(profile["name"], "Synthetic Person")
        self.assertEqual(profile["facts"][0]["id"], "fact-1")
        self.assertFalse(profile["facts"][0]["verified"])
        self.assertFalse(profile["facts"][0]["user_approved"])
        self.assertEqual(profile["facts"][0]["confidence"], 0.0)
        self.assertFalse(profile["answers"][0]["verified"])
        self.assertFalse(profile["answers"][0]["user_approved"])
        self.assertEqual(profile["answers"][0]["confidence"], 0.0)
        self.assertFalse(profile["preferences"]["company_discovery"]["company_discovery_enabled"])
        self.assertEqual(profile["preferences"]["application_route_preference"], "USER_CHOICE")
        self.assertEqual(profile["preferences"]["sensitive_answer_policies"]["RACE_ETHNICITY"], {
            "mode": "ALWAYS_REQUIRE_REVIEW", "response": None,
        })
        self.assertEqual(plan["uploaded_files"][0]["content"], b"synthetic uploaded resume")
        generated = plan["generated_documents"][0]
        self.assertEqual(generated["id"], "generated-doc-1")
        self.assertEqual(generated["sha256"], {
            "txt": hashlib.sha256(b"synthetic generated text").hexdigest(),
        })
        self.assertEqual(generated["files"], {"txt": b"synthetic generated text"})
        self.assertEqual(plan["history"]["jobs"][0]["id"], "private-job")
        search = plan["search_profiles"][0]
        self.assertFalse(search["enabled"])
        self.assertEqual(search["source_ids"], [])
        self.assertNotIn("scheduler", search["criteria"])

    def test_persistence_validation_clears_imported_employer_grants_without_changing_plan(self):
        from packages.domain.employer_verification import disabled_preference
        from packages.persistence.profile_restore import _validate_plan

        backup = _payload()
        # This grant-only persistence fixture has no resume or document files.
        for section in ("uploaded_resumes", "resume_revisions", "document_files", "documents"):
            backup[section] = []
        for snapshot in backup["profile_versions"]:
            snapshot["contact"]["preferences"]["company_discovery"]["employer_verification"] = {
                "version": 1, "mode": "GREENHOUSE_RECIPROCAL_V1", "activation_id": "a" * 32,
            }
        plan = build_restore_plan(backup, "restored-profile")
        original = copy.deepcopy(plan)
        profile, _, _, _, history, _ = _validate_plan(plan, "verification-restore")
        self.assertEqual(profile["preferences"]["company_discovery"]["employer_verification"],
                         disabled_preference())
        for snapshot in history["profile_versions"]:
            self.assertEqual(snapshot["contact"]["preferences"]["company_discovery"]["employer_verification"],
                             disabled_preference())
            self.assertFalse(snapshot["contact"]["preferences"]["company_discovery"]["company_discovery_enabled"])
        self.assertEqual(plan, original)

    def test_missing_optional_file_bytes_are_explicitly_warned(self):
        payload = _payload()
        payload["document_files"] = []

        result = preview_profile_restore(payload)
        plan = build_restore_plan(payload, "restored-profile")

        self.assertIn("UPLOADED_FILES_NOT_INCLUDED", result["warnings"])
        self.assertEqual(result["counts"]["uploaded_files"], 0)
        self.assertEqual(plan["uploaded_files"], [])

    def test_missing_generated_document_bytes_are_explicitly_reported(self):
        payload = _payload()
        payload["document_files"] = [
            item for item in payload["document_files"]
            if item["id"] != "generated-doc-1"
        ]

        preview = preview_profile_restore(payload)
        plan = build_restore_plan(payload, "restored-profile")

        self.assertIn("GENERATED_DOCUMENTS_NOT_INCLUDED", preview["warnings"])
        self.assertNotIn("generated_documents", preview["omitted_sections"])
        self.assertIn("generated_documents_without_verified_bytes", preview["omitted_sections"])
        self.assertEqual(plan["generated_documents"], [])

    def test_preview_names_history_dropped_for_unsafe_routes_and_foreign_job_links(self):
        payload = _payload()
        payload["application_routes"].append({
            **payload["application_routes"][0],
            "id": "route-unsafe",
            "provider": "unsafe-fixture",
            "url": "https://jobs.example.test/token/private/apply",
        })
        payload["application_route_choices"].append({
            "id": "choice-unsafe", "application_id": "application-1",
            "route_id": "route-unsafe", "requested_mode": "DRY_RUN",
            "state": "SELECTED", "created_at": "2026-10-11T12:00:00Z",
        })
        payload["ai_evaluation_runs"] = [{
            "id": "run-1", "profile_version": "v-current", "policy": {},
            "task_provider": "disabled", "task_model": "fixture",
            "evaluated_candidate_count": 1, "created_at": "2026-10-11T12:00:00Z",
        }]
        payload["ai_job_evaluations"] = [{
            "id": "evaluation-1", "run_id": "run-1", "job_id": "foreign-global-job",
            "title": "Private unrelated job", "company": "Unrelated employer",
            "deterministic_score": 50, "category": "MAYBE", "rationale": "fixture",
            "created_at": "2026-10-11T12:00:00Z",
        }]

        preview = preview_profile_restore(payload)
        self.assertIn("APPLICATION_HISTORY_PARTIALLY_RESTORED", preview["warnings"])
        self.assertIn("unsafe_application_routes", preview["omitted_sections"])
        self.assertIn("route_choices_without_safe_routes", preview["omitted_sections"])
        self.assertIn("ai_job_evaluation_history_without_safe_jobs", preview["omitted_sections"])
        self.assertNotIn("Private unrelated job", json.dumps(preview))

    def test_all_safety_filtered_jobs_omit_their_valid_descendants_and_bytes(self):
        payload = _payload()
        payload['application_routes'][0]['url'] = None
        payload['applications'][0]['application_url'] = None
        payload['job_matches'] = [{'id': 'match-1', 'job_id': 'private-job', 'profile_version': 'v-current'}]
        payload['attempts'] = [{'id': 'attempt-1', 'application_id': 'application-1',
                                'state': 'UNKNOWN', 'started_at': '2026-10-11T12:00:00Z'}]
        preview = preview_profile_restore(payload)
        self.assertEqual(preview['counts']['jobs'], 0)
        self.assertEqual(preview['counts']['applications'], 0)
        self.assertEqual(preview['counts']['generated_documents'], 0)
        self.assertIn('dependent_history_without_safe_routes', preview['omitted_sections'])
        plan = build_restore_plan(payload, 'fresh-target')
        for name in ('jobs', 'applications', 'job_matches', 'documents', 'attempts'):
            self.assertEqual(plan['history'][name], [])
        self.assertEqual(plan['generated_documents'], [])
        self.assertEqual(len(plan['uploaded_files']), 1)

    def test_safety_filtering_still_rejects_invalid_original_descendant_links(self):
        mutations = [
            ('applications', 'job_id'), ('documents', 'application_id'), ('documents', 'profile_version'),
            ('job_matches', 'job_id'), ('job_matches', 'profile_version'),
            ('application_route_choices', 'application_id'), ('application_route_choices', 'route_id'),
            ('attempts', 'application_id'), ('resume_workspace_revisions', 'job_id'),
            ('resume_workspace_revisions', 'profile_version'), ('interview_prep_packs', 'job_id'),
            ('interview_prep_packs', 'profile_version'),
        ]
        for section, field in mutations:
            with self.subTest(section=section, field=field):
                payload = _payload()
                payload['application_routes'][0]['url'] = None
                payload['applications'][0]['application_url'] = None
                payload['job_matches'] = [{'id': 'match', 'job_id': 'private-job', 'profile_version': 'v-current'}]
                payload['application_route_choices'] = [{'id': 'choice', 'application_id': 'application-1', 'route_id': 'route-1'}]
                payload['attempts'] = [{'id': 'attempt', 'application_id': 'application-1', 'state': 'UNKNOWN', 'started_at': '2026-10-11'}]
                payload['resume_workspace_revisions'] = [{'id': 'workspace', 'job_id': 'private-job', 'profile_version': 'v-current'}]
                payload['interview_prep_packs'] = [{'id': 'interview', 'job_id': 'private-job', 'profile_version': 'v-current'}]
                payload[section][0][field] = 'forged-missing-reference'
                with self.assertRaises(ProfileRestoreError):
                    build_restore_plan(payload, 'fresh-target')

    def test_filtered_graph_rejects_cross_job_choices_and_invalid_interview_story(self):
        payload = _payload()
        payload['jobs'].append({**payload['jobs'][0], 'id': 'other-job'})
        payload['application_routes'].append({**payload['application_routes'][0],
                                             'id': 'other-route', 'job_id': 'other-job'})
        payload['application_routes'][0]['url'] = None
        payload['applications'][0]['application_url'] = None
        payload['application_route_choices'] = [{'id': 'forged-choice',
            'application_id': 'application-1', 'route_id': 'other-route'}]
        with self.assertRaises(ProfileRestoreError):
            preview_profile_restore(payload)
        payload['application_route_choices'] = []
        payload['interview_prep_packs'] = [{'id': 'pack', 'job_id': 'private-job',
            'profile_version': 'v-current', 'selected_story_revision_ids': ['missing-story']}]
        with self.assertRaises(ProfileRestoreError):
            preview_profile_restore(payload)

    def test_rejects_unsupported_version_export_and_malformed_current_snapshot(self):
        for update in (
            {"schema_version": 0},
            {"schema_version": 3},
            {"export_type": "database_dump"},
        ):
            payload = _payload()
            payload.update(update)
            with self.subTest(update=update), self.assertRaises(ProfileRestoreError):
                preview_profile_restore(payload)

        payload = _payload()
        payload["profile_versions"][0]["profile_id"] = "foreign-profile"
        with self.assertRaises(ProfileRestoreError):
            build_restore_plan(payload, "restored-profile")

    def test_rejects_duplicate_fact_and_answer_ids_and_bad_file_integrity(self):
        payload = _payload()
        payload["facts"].append(copy.deepcopy(payload["facts"][0]))
        with self.assertRaises(ProfileRestoreError):
            build_restore_plan(payload, "restored-profile")

        payload = _payload()
        payload["profile_versions"][0]["answers"].append(
            copy.deepcopy(payload["profile_versions"][0]["answers"][0]))
        with self.assertRaises(ProfileRestoreError):
            build_restore_plan(payload, "restored-profile")

        payload = _payload()
        original_size = payload["document_files"][0]["size_bytes"]
        payload["document_files"][0]["content_base64"] = base64.b64encode(
            b"X" * original_size,
        ).decode()
        with self.assertRaises(ProfileRestoreError):
            build_restore_plan(payload, "restored-profile")

    def test_rejects_foreign_application_linkage_and_unsafe_route_without_replaying(self):
        payload = _payload()
        payload["applications"][0]["profile_id"] = "foreign-profile"
        with self.assertRaises(ProfileRestoreError):
            build_restore_plan(payload, "restored-profile")

        payload = _payload()
        payload["application_routes"][0]["url"] = "https://example.test/session/private"
        with self.assertRaises(ProfileRestoreError):
            build_restore_plan(payload, "restored-profile")

    def test_rejects_source_profile_target_and_cross_profile_resume_revision(self):
        payload = _payload()
        with self.assertRaises(ProfileRestoreError):
            build_restore_plan(payload, "source-profile")

        payload["resume_revisions"][0]["profile_id"] = "foreign-profile"
        with self.assertRaises(ProfileRestoreError):
            build_restore_plan(payload, "restored-profile")

    def test_rejects_oversize_deep_and_duplicate_key_json(self):
        payload = _payload()
        with self.assertRaises(ProfileRestoreError):
            preview_profile_restore(json.dumps(payload) + " " * (5 * 1024 * 1024))

        nested = _payload()
        value = []
        for _ in range(50):
            value = [value]
        nested["extra"] = value
        with self.assertRaises(ProfileRestoreError):
            preview_profile_restore(nested)

        with self.assertRaises(ProfileRestoreError):
            preview_profile_restore('{"schema_version":1,"schema_version":1}')


if __name__ == "__main__":
    unittest.main()
