"""Pure, preparation-only application kit manifest construction.

This module does not read storage, persist records, render document contents,
authorize an application action, or send a follow-up. Callers must supply the
selected artifact snapshots and the current profile/job bindings.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any


_SCHEMA = "application-kit-manifest-v1"
_REQUIRED = ("tailored_resume", "cover_letter", "draft_answers")
_OPTIONAL = ("follow_up",)
_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
_ARTIFACT_SHA_FORMATS = {
    "tailored_resume": frozenset(("docx", "pdf", "txt")),
    "cover_letter": frozenset(("docx", "pdf", "txt")),
    "draft_answers": frozenset(("txt",)),
    "follow_up": frozenset(("txt",)),
}


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _status_add(states: list[str], state: str) -> None:
    if state not in states:
        states.append(state)


def _artifact_binding(name: str, artifact: Any, *, profile_id: str,
                      profile_version: str, job_id: str,
                      job_fingerprint: str, source_facts: dict[str, Any],
                      generation_error: str | None) -> dict:
    generation_failed = generation_error is not None
    warning = {"generation_error": generation_error} if generation_failed else {}
    if artifact is None:
        return {"artifact_type": name, "state": "missing", "review_required": generation_failed,
                **({"states": ["generation_failed"]} if generation_failed else {}), **warning}
    if not isinstance(artifact, dict):
        return {"artifact_type": name, "state": "unsupported", "review_required": False}

    states = ["generation_failed"] if generation_failed else []
    required = ("artifact_id", "version", "profile_id", "profile_version",
                "job_id", "job_fingerprint", "source_facts")
    if any(key not in artifact for key in required):
        _status_add(states, "unsupported")
    if (not _text(artifact.get("artifact_id"))
            or isinstance(artifact.get("version"), bool)
            or not isinstance(artifact.get("version"), (str, int))
            or not _text(str(artifact.get("version", "")))
            or not _text(artifact.get("profile_id"))
            or not _text(artifact.get("profile_version"))
            or not _text(artifact.get("job_id"))
            or not _text(artifact.get("job_fingerprint"))
            or not isinstance(artifact.get("source_facts"), list)):
        _status_add(states, "unsupported")

    if artifact.get("profile_id") != profile_id or artifact.get("job_id") != job_id:
        _status_add(states, "foreign")
    if (artifact.get("profile_version") != profile_version
            or artifact.get("job_fingerprint") != job_fingerprint):
        _status_add(states, "stale")

    bound_facts = []
    raw_facts = artifact.get("source_facts")
    if not isinstance(raw_facts, list):
        raw_facts = []
    elif not raw_facts:
        _status_add(states, "unsupported")
    seen: set[str] = set()
    for reference in raw_facts:
        if not isinstance(reference, dict):
            _status_add(states, "unsupported")
            continue
        fact_id, fingerprint = reference.get("fact_id"), reference.get("fingerprint")
        if not _text(fact_id) or not _text(fingerprint) or fact_id in seen:
            _status_add(states, "unsupported")
            continue
        seen.add(fact_id)
        source = source_facts.get(fact_id)
        if not isinstance(source, dict):
            _status_add(states, "missing_source")
            continue
        if source.get("profile_id") != profile_id:
            _status_add(states, "foreign_source")
        if source.get("fingerprint") != fingerprint:
            _status_add(states, "stale_source")
        if source.get("status") in {"PENDING", "pending", "REVIEW_PENDING"}:
            _status_add(states, "pending_fact")
        elif source.get("status") not in {"VERIFIED", "APPROVED", "verified", "approved"}:
            _status_add(states, "unsupported_source")
        bound_facts.append({"fact_id": fact_id, "fingerprint": fingerprint})

    answer_bindings = []
    raw_answers = artifact.get("answers") if name == "draft_answers" else None
    if raw_answers is not None:
        if not isinstance(raw_answers, list) or not raw_answers:
            _status_add(states, "unsupported")
        else:
            for answer in raw_answers:
                if (not isinstance(answer, dict) or not _text(answer.get("answer_id"))
                        or isinstance(answer.get("version"), bool)
                        or not isinstance(answer.get("version"), (str, int))
                        or not _text(str(answer.get("version", "")))):
                    _status_add(states, "unsupported")
                    continue
                answer_sensitive = answer.get("sensitive") is True
                answer_bindings.append({
                    "answer_id": answer["answer_id"],
                    "version": answer["version"],
                    "review_required": answer_sensitive,
                    **({"sensitive_value": "[REDACTED]"} if answer_sensitive else {}),
                })
    sensitive = name == "draft_answers" and (
        artifact.get("sensitive") is True
        or (isinstance(raw_answers, list) and any(
            answer.get("sensitive") is True for answer in raw_answers
            if isinstance(answer, dict)
        ))
    )
    review_required = generation_failed or sensitive or any(state in states for state in (
        "missing_source", "foreign_source", "stale_source", "pending_fact",
        "unsupported_source", "unsupported", "foreign", "stale",
    ))
    if sensitive:
        _status_add(states, "sensitive_review")
    hashes = {}
    if "sha256" in artifact:
        raw_hashes = artifact.get("sha256")
        allowed = _ARTIFACT_SHA_FORMATS.get(
            name, frozenset(("docx", "pdf", "txt")))
        if (not isinstance(raw_hashes, dict)
                or any(not isinstance(fmt, str) or fmt not in allowed
                       or not isinstance(digest, str)
                       or not _SHA256_HEX.fullmatch(digest)
                       for fmt, digest in raw_hashes.items())
                or (name in {"draft_answers", "follow_up"}
                    and set(raw_hashes) != {"txt"})):
            _status_add(states, "unsupported")
        else:
            hashes = dict(raw_hashes)
    return {
        "artifact_type": name,
        "artifact_id": artifact.get("artifact_id") if _text(artifact.get("artifact_id")) else None,
        "version": artifact.get("version") if isinstance(artifact.get("version"), (str, int))
        and not isinstance(artifact.get("version"), bool) else None,
        "profile_id": artifact.get("profile_id") if _text(artifact.get("profile_id")) else None,
        "profile_version": artifact.get("profile_version") if _text(artifact.get("profile_version")) else None,
        "job_id": artifact.get("job_id") if _text(artifact.get("job_id")) else None,
        "job_fingerprint": artifact.get("job_fingerprint") if _text(artifact.get("job_fingerprint")) else None,
        "source_facts": sorted(bound_facts, key=lambda row: row["fact_id"]),
        **warning,
        **({"sha256": hashes} if hashes else {}),
        **({"answers": sorted(answer_bindings, key=lambda row: row["answer_id"])}
           if name == "draft_answers" and raw_answers is not None else {}),
        "state": "ready" if not states else "review_required",
        "states": sorted(states),
        "review_required": review_required,
        # Sensitive answer values and arbitrary artifact fields are never copied.
        **({"sensitive_value": "[REDACTED]"} if sensitive else {}),
    }


def build_application_kit_manifest(*, profile: Any, job: Any,
                                   artifacts: Any, source_facts: Any,
                                   generation_failures=None) -> dict:
    """Build a deterministic manifest from selected, caller-supplied snapshots.

    Artifact values are metadata envelopes with ``artifact_id``, ``version``,
    exact profile/job bindings, and ``source_facts`` entries containing
    ``fact_id`` and ``fingerprint``. ``source_facts`` maps fact IDs to records
    with ``profile_id``, ``fingerprint``, and an approved/verified status.
    Content, answers and sensitive values are deliberately excluded.
    """
    valid_profile = isinstance(profile, dict) and _text(profile.get("id")) and _text(profile.get("version"))
    valid_job = isinstance(job, dict) and _text(job.get("id")) and _text(job.get("fingerprint"))
    profile_id = profile.get("id") if valid_profile else None
    profile_version = profile.get("version") if valid_profile else None
    job_id = job.get("id") if valid_job else None
    job_fingerprint = job.get("fingerprint") if valid_job else None
    catalog = source_facts if isinstance(source_facts, dict) else {}
    selected = artifacts if isinstance(artifacts, dict) else {}

    bindings = {}
    for name in (*_REQUIRED, *_OPTIONAL):
        bindings[name] = _artifact_binding(
            name, selected.get(name), profile_id=profile_id,
            profile_version=profile_version, job_id=job_id,
            job_fingerprint=job_fingerprint, source_facts=catalog,
            generation_error=(generation_failures or {}).get(name),
        ) if valid_profile and valid_job else {
            "artifact_type": name,
            "state": "missing" if selected.get(name) is None else "unsupported",
            "review_required": selected.get(name) is not None,
            **({"states": ["unsupported_context"]} if selected.get(name) is not None else {}),
        }

    context_states = []
    if not valid_profile:
        context_states.append("unsupported_profile_binding")
    if not valid_job:
        context_states.append("unsupported_job_binding")
    identity = {
        "schema": _SCHEMA,
        "profile": {"id": profile_id, "version": profile_version},
        "job": {"id": job_id, "fingerprint": job_fingerprint},
        "artifacts": bindings,
        "context_states": sorted(context_states),
        "mode": "PREPARATION_ONLY",
    }
    digest = hashlib.sha256(_canonical(identity)).hexdigest()
    return {
        **identity,
        "manifest_id": digest,
        "identity_sha256": digest,
        "review_required": bool(context_states) or any(
            binding.get("review_required") or binding.get("state") != "ready"
            for binding in bindings.values()
            if binding.get("state") != "missing" or binding["artifact_type"] in _REQUIRED
        ),
        "submission_authorized": False,
        "send_authorized": False,
    }
