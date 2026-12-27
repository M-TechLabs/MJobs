"""Pure manifest contract tests for MJ-REF-054 / issue #465."""
from copy import deepcopy

from apps.api.application_kit_manifest import build_application_kit_manifest


PROFILE = {"id": "profile-1", "version": "profile-v7"}
JOB = {"id": "job-1", "fingerprint": "job-fingerprint-3"}
SOURCES = {
    "fact-a": {"profile_id": "profile-1", "fingerprint": "fact-hash-a", "status": "VERIFIED"},
    "fact-b": {"profile_id": "profile-1", "fingerprint": "fact-hash-b", "status": "APPROVED"},
}


def artifact(name, version, *facts, **extra):
    return {
        "artifact_id": f"{name}-id",
        "version": version,
        "profile_id": PROFILE["id"],
        "profile_version": PROFILE["version"],
        "job_id": JOB["id"],
        "job_fingerprint": JOB["fingerprint"],
        "source_facts": [
            {"fact_id": fact_id, "fingerprint": SOURCES[fact_id]["fingerprint"]}
            for fact_id in facts
        ],
        **extra,
    }


def complete_artifacts():
    return {
        "tailored_resume": artifact("resume", 4, "fact-a"),
        "cover_letter": artifact("letter", 2, "fact-b"),
        "draft_answers": artifact("answers", "rev-9", "fact-a", "fact-b"),
        "follow_up": artifact("follow-up", 1, "fact-a"),
    }


def build(artifacts=None, sources=None, profile=None, job=None):
    return build_application_kit_manifest(
        profile=PROFILE if profile is None else profile,
        job=JOB if job is None else job,
        artifacts=complete_artifacts() if artifacts is None else artifacts,
        source_facts=SOURCES if sources is None else sources,
    )


def test_exact_selected_artifact_versions_and_source_lineage_are_bound():
    manifest = build()
    resume = manifest["artifacts"]["tailored_resume"]
    assert resume["artifact_id"] == "resume-id"
    assert resume["version"] == 4
    assert resume["profile_version"] == PROFILE["version"]
    assert resume["job_fingerprint"] == JOB["fingerprint"]
    assert resume["source_facts"] == [{"fact_id": "fact-a", "fingerprint": "fact-hash-a"}]
    assert manifest["profile"] == PROFILE
    assert manifest["job"] == JOB
    assert manifest["artifacts"]["follow_up"]["version"] == 1


def test_missing_and_unsupported_artifacts_fail_closed():
    selected = complete_artifacts()
    selected.pop("follow_up")
    selected["cover_letter"] = {"text": "not a versioned artifact"}
    manifest = build(artifacts=selected)
    assert manifest["artifacts"]["follow_up"]["state"] == "missing"
    assert manifest["artifacts"]["cover_letter"]["state"] == "review_required"
    assert "unsupported" in manifest["artifacts"]["cover_letter"]["states"]
    assert manifest["review_required"] is True


def test_stale_foreign_and_pending_fact_states_are_explicit():
    selected = complete_artifacts()
    selected["tailored_resume"]["profile_version"] = "old-profile"
    selected["cover_letter"]["job_id"] = "another-job"
    sources = deepcopy(SOURCES)
    sources["fact-a"]["status"] = "PENDING"
    sources["fact-b"]["profile_id"] = "another-profile"
    manifest = build(selected, sources)
    assert "stale" in manifest["artifacts"]["tailored_resume"]["states"]
    assert "foreign" in manifest["artifacts"]["cover_letter"]["states"]
    assert "pending_fact" in manifest["artifacts"]["tailored_resume"]["states"]
    assert "foreign_source" in manifest["artifacts"]["cover_letter"]["states"]


def test_missing_or_mismatched_fact_provenance_is_not_inferred():
    selected = complete_artifacts()
    selected["draft_answers"]["source_facts"].append(
        {"fact_id": "not-in-catalog", "fingerprint": "claimed-hash"},
    )
    selected["tailored_resume"]["source_facts"][0]["fingerprint"] = "old-hash"
    selected["cover_letter"]["source_facts"] = []
    manifest = build(selected)
    assert "missing_source" in manifest["artifacts"]["draft_answers"]["states"]
    assert "stale_source" in manifest["artifacts"]["tailored_resume"]["states"]
    assert "unsupported" in manifest["artifacts"]["cover_letter"]["states"]


def test_sensitive_answer_values_are_never_copied_and_require_review():
    selected = complete_artifacts()
    selected["draft_answers"].update({
        "answers": [{
            "answer_id": "answer-1", "version": 3, "sensitive": True,
            "answer_text": "secret value",
        }],
    })
    manifest = build(selected)
    answer = manifest["artifacts"]["draft_answers"]
    assert answer["review_required"] is True
    assert "sensitive_review" in answer["states"]
    assert answer["answers"] == [{
        "answer_id": "answer-1", "version": 3, "review_required": True,
        "sensitive_value": "[REDACTED]",
    }]
    assert "secret value" not in repr(manifest)
    assert "answer_text" not in repr(manifest)


def test_identity_is_canonical_idempotent_and_tracks_selected_versions():
    selected = complete_artifacts()
    first = build(selected)
    reordered = {name: dict(reversed(list(value.items()))) for name, value in reversed(list(selected.items()))}
    second = build(reordered)
    assert first["identity_sha256"] == second["identity_sha256"]
    selected["tailored_resume"]["version"] = 5
    changed = build(selected)
    assert changed["identity_sha256"] != first["identity_sha256"]


def test_identity_tracks_job_snapshot_and_source_fact_fingerprints():
    first = build()
    changed_sources = deepcopy(SOURCES)
    changed_sources["fact-a"]["fingerprint"] = "fact-hash-a2"
    source_changed = build(sources=changed_sources)
    assert source_changed["identity_sha256"] != first["identity_sha256"]
    assert "stale_source" in source_changed["artifacts"]["tailored_resume"]["states"]

    changed_job = build(job={**JOB, "fingerprint": "job-fingerprint-4"})
    assert changed_job["identity_sha256"] != first["identity_sha256"]
    assert "stale" in changed_job["artifacts"]["tailored_resume"]["states"]
    assert changed_job["job"]["fingerprint"] == "job-fingerprint-4"


def test_manifest_is_preparation_only_and_never_authorizes_submission_or_send():
    manifest = build()
    assert manifest["mode"] == "PREPARATION_ONLY"
    assert manifest["submission_authorized"] is False
    assert manifest["send_authorized"] is False
    assert "submit" not in manifest
    assert "send" not in manifest


def test_malformed_or_unsupported_digest_maps_are_not_normalized_away():
    selected = complete_artifacts()
    selected["tailored_resume"]["sha256"] = {
        "txt": "not-a-digest", "jpeg": "b" * 64,
    }
    manifest = build(artifacts=selected)
    resume = manifest["artifacts"]["tailored_resume"]
    assert "unsupported" in resume["states"]
    assert resume["state"] == "review_required"
    assert "sha256" not in resume

    selected = complete_artifacts()
    selected["cover_letter"]["sha256"] = {"txt": "c" * 64, "pdf": "d" * 64}
    manifest = build(artifacts=selected)
    cover = manifest["artifacts"]["cover_letter"]
    assert cover["state"] == "ready"
    assert cover["sha256"] == {"txt": "c" * 64, "pdf": "d" * 64}

    selected = complete_artifacts()
    selected["draft_answers"]["sha256"] = {"txt": "e" * 64, "pdf": "f" * 64}
    manifest = build(artifacts=selected)
    draft = manifest["artifacts"]["draft_answers"]
    assert "unsupported" in draft["states"]
    assert "sha256" not in draft
