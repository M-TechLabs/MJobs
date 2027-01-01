"""Synthetic offline tests for durable #131 selection provenance receipts."""

from datetime import UTC, datetime, timedelta
import hashlib
import json
from unittest.mock import patch

import pytest
from sqlalchemy import insert, select, update

from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import adapter_evidence_receipts
from services.applications.adapter_evidence_receipts import (
    _digest as evidence_digest,
)
from services.applications.adapter_evidence_receipts import (
    _implementation_revision,
    read_current_adapter_evidence,
    record_adapter_evidence,
)
from services.applications.adapters.ashby import AshbyApplicationAdapter
from services.applications.application_adapter import (
    ApplicationContext,
    CurrentAutomationPolicy,
    OperationEphemeralBrowserProfile,
    bind_application_adapter,
)
from services.applications.attempt_history import (
    STARTED,
    _event_id,
    attempt_id_for_request,
    input_fingerprint,
    input_snapshot,
)
from services.applications.form_match_provenance_receipt import (
    ACTION,
    FIELD_KEYS,
    _digest as provenance_digest,
    build_selection_provenance,
    read_selection_provenance,
    record_selection_provenance,
    validate_selection_provenance,
)
from services.applications.preflight import questionnaire_fingerprint


def _field(name, tag, input_type, aria_label, field_id=None):
    return {
        "name": name,
        "tag": tag,
        "input_type": input_type,
        "aria_label": aria_label,
        "id": field_id,
        "placeholder": None,
        "labels": [],
        "nearby_text": None,
        "role": None,
        "sensitivity": "STANDARD",
        "ambiguous": False,
        "required": True,
    }


_ANALYSIS = {
    "status": "PASS",
    "reason": None,
    "fields": [
        _field("name", "input", "text", "Name"),
        _field("email", "input", "email", "Email"),
        _field("country", "input", "text", "Country"),
        _field("remote", "input", "text", "Remote role"),
        _field("resume", "input", "file", "Resume"),
        _field("cover_letter", "input", "file", "Cover letter"),
        _field("fixture_question", "textarea", None, "Approved fixture answer"),
    ],
}
_CONTROL_REQUIRED = {key: True for key in FIELD_KEYS}
_HASHES = {
    "observation_sha256": "1" * 64,
    "analysis_sha256": "2" * 64,
    "template_sha256": "3" * 64,
}
_EXPECTED_CONTROLS = {
    "name": "control-0",
    "email": "control-1",
    "country": "control-2",
    "remote": "control-3",
    "resume": "control-4",
    "cover_letter": "control-5",
    "fixture_question": "control-6",
}


def _analysis_for(
    provider, *, id_overrides=None, aria_overrides=None, label_overrides=None,
):
    analysis = json.loads(json.dumps(_ANALYSIS))
    id_overrides = id_overrides or {}
    aria_overrides = aria_overrides or {}
    label_overrides = label_overrides or {}
    for field in analysis["fields"]:
        if provider == "ashby":
            field["id"] = "ashby-" + field["name"].replace("_", "-")
        if field["name"] in id_overrides:
            field["id"] = id_overrides[field["name"]]
        if field["name"] in aria_overrides:
            field["aria_label"] = aria_overrides[field["name"]]
        if field["name"] in label_overrides:
            field["labels"] = list(label_overrides[field["name"]])
    return analysis


def _payload(provider="greenhouse", **analysis_options):
    return build_selection_provenance(
        provider=provider,
        analysis=_analysis_for(provider, **analysis_options),
        control_required=_CONTROL_REQUIRED,
        application_id="synthetic-app-131",
        attempt_id="synthetic-attempt-131",
        **_HASHES,
    )


def _observation_receipt(payload):
    return {
        "application_id": payload["application_id"],
        "attempt_id": payload["attempt_id"],
        "provider": payload["provider"],
        "observation_sha256": payload["observation_sha256"],
        "analysis_sha256": payload["analysis_sha256"],
        "template_sha256": payload["template_sha256"],
        "observation": {
            "status": "PASS",
            "fields": [
                {"field_key": key} for key in sorted(FIELD_KEYS)
            ],
        },
    }


@pytest.mark.parametrize("provider", ["greenhouse", "lever", "ashby"])
def test_selection_provenance_is_value_free_stable_and_bound(provider):
    payload = _payload(provider)

    assert payload is not None
    assert payload["provider"] == provider
    assert payload["schema_version"] == 1
    assert [row["field_key"] for row in payload["fields"]] == sorted(FIELD_KEYS)
    assert all(row["status"] == "MATCHED"
               and row["tier"] == "STABLE_ADAPTER_SELECTORS"
               and row["reason"] is None
               for row in payload["fields"])
    assert {row["field_key"]: row["control_id"] for row in payload["fields"]} == (
        _EXPECTED_CONTROLS)
    serialized = json.dumps(payload, sort_keys=True)
    for private_value in ("Approved fixture answer", "<form", "aria-label"):
        assert private_value not in serialized
    assert validate_selection_provenance(
        payload,
        application_id=payload["application_id"],
        attempt_id=payload["attempt_id"],
        observation_receipt=_observation_receipt(payload),
    ) == payload


@pytest.mark.parametrize(
    ("aria_override", "label_override", "expected_tier"),
    [
        (None, None, "ARIA_ROLES"),
        ("Unrelated prompt", None, "SEMANTIC_DOM"),
        ("Unrelated prompt", ["Name"], "LABELS"),
    ],
)
def test_selection_provenance_records_genuine_lower_fallback_tier(
    aria_override, label_override, expected_tier,
):
    aria_overrides = None if aria_override is None else {"name": aria_override}
    label_overrides = None if label_override is None else {
        "name": label_override}
    payload = _payload(
        "ashby",
        id_overrides={"name": "forged-ashby-name"},
        aria_overrides=aria_overrides,
        label_overrides=label_overrides,
    )

    assert payload is not None
    rows = {row["field_key"]: row for row in payload["fields"]}
    assert rows["name"]["tier"] == expected_tier
    assert rows["name"]["control_id"] == "control-0"
    assert all(
        rows[key]["tier"] == "STABLE_ADAPTER_SELECTORS"
        for key in FIELD_KEYS if key != "name"
    )


def _synthetic_witness(tmp_path, *, analysis, template=None):
    store = Store(f"sqlite:///{(tmp_path / 'selection-witness.sqlite').as_posix()}")
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    store.save_profile({
        "id": "fixture", "name": "Alex Fixture",
        "email": "alex@example.test", "answers": [], "facts": [],
    })
    profile = store.profile("fixture")
    profile_version = profile["version"]
    request_id = "selection-witness-request-131"
    application_id = "selection-witness-app-131"
    attempt_id = attempt_id_for_request(application_id, request_id)
    route_id = "selection-witness-route-131"
    job_id = "selection-witness-job-131"
    company_id = "selection-witness-company-131"
    url = "http://127.0.0.1:18792/ats/native/ashby/B"
    observed_at = (datetime.now(UTC) - timedelta(seconds=1)).isoformat(
        timespec="microseconds")
    started_at = (datetime.fromisoformat(observed_at)
                  - timedelta(seconds=1)).isoformat(timespec="microseconds")
    worker_at = (datetime.fromisoformat(observed_at)
                 - timedelta(seconds=2)).isoformat(timespec="microseconds")
    template = template or (
        "<!doctype html><form>"
        "<input id='ashby-name' aria-label='Name' name='name'>"
        "</form>"
    )
    observed = {
        "provider": "ashby",
        "template_sha256": hashlib.sha256(template.encode("utf-8")).hexdigest(),
        "analysis_sha256": evidence_digest(analysis),
        "analysis": analysis,
    }
    questionnaire = {
        "provider": "mock-ats",
        "tenant": "example",
        "requisition": "B",
        "template_version": "native-form-v1",
        "revision": 1,
        "contract_sha256": "c" * 64,
    }
    metadata_fingerprint = questionnaire_fingerprint({
        **questionnaire, "owned_native": observed,
    })
    with store.engine.begin() as connection:
        connection.execute(insert(m.companies), {
            "id": company_id, "name": "Synthetic Company",
            "domain": "example.invalid",
        })
        connection.execute(insert(m.jobs), {
            "id": job_id, "company_id": company_id,
            "requisition": "B", "title": "Synthetic role",
            "description": "Synthetic description", "skills": [],
            "location": "Remote", "remote_type": "REMOTE",
        })
        connection.execute(insert(m.routes), {
            "id": route_id, "job_id": job_id, "company_id": company_id,
            "provider": "mock-ats", "tenant": "example", "requisition": "B",
            "url": url,
        })
        connection.execute(insert(m.applications), {
            "id": application_id, "job_id": job_id, "route_id": route_id,
            "profile_id": "fixture", "profile_version": profile_version,
            "state": "FILLING", "target": "MOCK", "fact_ids": [], "trace": [],
            "document_version": 1, "confirmation": None,
            "created_at": observed_at,
        })
        for document_id, kind in (
                ("selection-witness-cover-131", "cover-letter"),
                ("selection-witness-resume-131", "resume")):
            connection.execute(insert(m.documents), {
                "id": document_id, "application_id": application_id,
                "kind": kind, "version": 1,
                "profile_version": profile_version,
                "files": {"pdf": kind + ".pdf"}, "fact_ids": [],
                "sha256": {"pdf": "d" * 64},
                "template": "synthetic-131", "created_at": observed_at,
                "generation_model": None, "generation_context": None,
            })
    application = store.application(application_id)
    with store.engine.connect() as connection:
        route = dict(connection.execute(select(m.routes).where(
            m.routes.c.id == route_id)).mappings().one())
        job = dict(connection.execute(select(m.jobs).where(
            m.jobs.c.id == job_id)).mappings().one())
        documents = [dict(row) for row in connection.execute(select(m.documents).where(
            m.documents.c.application_id == application_id,
        ).order_by(m.documents.c.kind, m.documents.c.id)).mappings()]
    snapshot = input_snapshot(application, route, documents, submit=False)
    fingerprint = input_fingerprint(snapshot)
    params = {
        "run_contract_version": 1,
        "submit": False,
        "input_snapshot": snapshot,
        "input_fingerprint": fingerprint,
    }
    with store.engine.begin() as connection:
        connection.execute(insert(m.operations), {
            "id": request_id, "kind": "APPLY_MOCK", "entity_id": application_id,
            "params": params, "state": "RUNNING", "updated_at": observed_at,
            "attempt_count": 1, "progress": 0, "retry_count": 0,
            "recovery_metadata": {}, "cancel_requested": False,
            "started_at": started_at,
        })
        connection.execute(insert(m.attempts), {
            "id": attempt_id, "application_id": application_id,
            "state": "RUNNING", "steps": [], "started_at": started_at,
        })
        connection.execute(insert(m.audit), {
            "id": "selection-witness-claim-131", "entity_id": request_id,
            "action": "OPERATION_ATTEMPT_STARTED",
            "payload": {"attempt_count": 1}, "timestamp": worker_at,
        })
        connection.execute(insert(m.audit), {
            "id": "selection-witness-preflight-131", "entity_id": application_id,
            "action": "APPLICATION_QUESTION_PREFLIGHT",
            "payload": {
                "result": "PASS", "profile_version": profile_version,
                "document_version": 1, "route_id": route_id,
                "metadata_fingerprint": metadata_fingerprint,
            },
            "timestamp": started_at,
        })
        connection.execute(insert(m.audit), {
            "id": _event_id(STARTED, attempt_id), "entity_id": application_id,
            "action": STARTED, "timestamp": started_at,
            "payload": {
                "schema_version": 1, "attempt_id": attempt_id,
                "adapter": "mock-ats", "input_fingerprint": fingerprint,
                "snapshot": snapshot,
            },
        })
    context = ApplicationContext(
        profile=profile, job=job, route=route,
        resume=next(row for row in documents if row["kind"] == "resume"),
        cover_letter=next(
            row for row in documents if row["kind"] == "cover-letter"),
        answer_bank={},
        browser_profile=OperationEphemeralBrowserProfile(
            operation_id=request_id, application_id=application_id),
        automation_policy=CurrentAutomationPolicy(submission_requested=False),
    )
    adapter = bind_application_adapter(AshbyApplicationAdapter(), context, "ashby")
    return {
        "store": store, "application": application, "route": route,
        "profile": profile, "documents": documents, "adapter": adapter,
        "native": {"provider": "ashby", "requisition": "B",
                   "path": "/ats/native/ashby/B"},
        "questionnaire": questionnaire, "observed": observed,
        "template": template, "analysis": analysis,
        "request_id": request_id, "application_id": application_id,
        "attempt_id": attempt_id, "observed_at": observed_at,
    }


@pytest.mark.parametrize(
    ("aria_override", "label_override", "expected_tier"),
    [
        (None, None, "ARIA_ROLES"),
        ("Unrelated prompt", None, "SEMANTIC_DOM"),
        ("Unrelated prompt", ["Name"], "LABELS"),
    ],
)
def test_record_adapter_evidence_entry_reopen_persists_fallback_tier(
    tmp_path, aria_override, label_override, expected_tier,
):
    aria_overrides = None if aria_override is None else {"name": aria_override}
    label_overrides = None if label_override is None else {
        "name": label_override}
    analysis = _analysis_for(
        "ashby", id_overrides={"name": "forged-ashby-name"},
        aria_overrides=aria_overrides,
        label_overrides=label_overrides,
    )
    witness = _synthetic_witness(tmp_path, analysis=analysis)
    store = witness["store"]
    try:
        revision = _implementation_revision("ashby", witness["adapter"])
        recorded = record_adapter_evidence(
            store,
            application=witness["application"],
            route=witness["route"],
            profile=witness["profile"],
            documents=witness["documents"],
            adapter=witness["adapter"],
            native=witness["native"],
            questionnaire=witness["questionnaire"],
            observed=witness["observed"],
            template=witness["template"],
            analysis=witness["analysis"],
            implementation_revision_before=revision,
            implementation_revision_after=revision,
            observed_at_utc=witness["observed_at"],
            attempt_id=witness["attempt_id"],
            request_id=witness["request_id"],
            control_required=_CONTROL_REQUIRED,
        )
        assert recorded["observation"]["status"] == "PASS"
        assert all(set(field) == {
            "field_key", "tag", "input_type", "required", "sensitivity",
            "ambiguous",
        } for field in recorded["observation"]["fields"])
        with store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == witness["request_id"],
            ).values(state="COMPLETED"))
            connection.execute(update(m.attempts).where(
                m.attempts.c.id == witness["attempt_id"],
            ).values(state="DRY_RUN_COMPLETE"))
    finally:
        store.engine.dispose()

    reopened = Store(store.url)
    try:
        receipt = read_current_adapter_evidence(
            reopened, witness["application_id"], witness["attempt_id"])
        assert receipt is not None
        provenance = read_selection_provenance(
            reopened, witness["application_id"], witness["attempt_id"])
        assert provenance is not None
        rows = {row["field_key"]: row for row in provenance["fields"]}
        assert rows["name"]["tier"] == expected_tier
        assert rows["name"]["control_id"] == "control-0"
        assert all(
            rows[key]["tier"] == "STABLE_ADAPTER_SELECTORS"
            for key in FIELD_KEYS if key != "name"
        )
        serialized = json.dumps(
            {"receipt": receipt, "provenance": provenance}, sort_keys=True)
        for private_value in (
                witness["template"], "Approved fixture answer",
                witness["profile"]["name"], witness["profile"]["email"]):
            assert private_value not in serialized

        digest_valid_mismatch = json.loads(json.dumps(provenance))
        digest_valid_mismatch["observation_sha256"] = "f" * 64
        digest_valid_mismatch["receipt_sha256"] = provenance_digest({
            key: value for key, value in digest_valid_mismatch.items()
            if key != "receipt_sha256"
        })
        assert validate_selection_provenance(
            digest_valid_mismatch,
            application_id=witness["application_id"],
            attempt_id=witness["attempt_id"],
            observation_receipt=receipt,
        ) is None
        with reopened.engine.begin() as connection:
            event_id = connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == witness["application_id"],
                m.audit.c.action == ACTION,
            )).scalar_one()
            connection.execute(update(m.audit).where(
                m.audit.c.id == event_id,
            ).values(payload=digest_valid_mismatch))
        assert read_selection_provenance(
            reopened, witness["application_id"], witness["attempt_id"],
        ) is None
    finally:
        reopened.engine.dispose()


def test_selection_provenance_reload_roundtrip_and_refusals(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'selection-db.sqlite').as_posix()}")
    store.migrate()
    payload = _payload()
    assert payload is not None
    try:
        with store.engine.begin() as connection:
            recorded = record_selection_provenance(
                store, connection,
                application_id=payload["application_id"],
                attempt_id=payload["attempt_id"],
                provider=payload["provider"],
                analysis=_analysis_for(payload["provider"]),
                control_required=_CONTROL_REQUIRED,
                **_HASHES,
            )
            assert recorded == payload
            rows = list(connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == payload["application_id"],
                m.audit.c.action == ACTION,
            )).scalars())
            assert rows == [payload]
    finally:
        store.engine.dispose()

    reopened = Store(store.url)
    try:
        receipt = _observation_receipt(payload)
        with patch(
            "services.applications.adapter_evidence_receipts."
            "read_current_adapter_evidence",
            return_value=receipt,
        ):
            assert read_selection_provenance(
                reopened, payload["application_id"], payload["attempt_id"],
            ) == payload
            assert read_selection_provenance(
                reopened, payload["application_id"], "other-attempt",
            ) is None

        semantic_mismatch = json.loads(json.dumps(receipt))
        semantic_mismatch["observation"]["fields"][0]["field_key"] = "unexpected"
        with patch(
            "services.applications.adapter_evidence_receipts."
            "read_current_adapter_evidence",
            return_value=semantic_mismatch,
        ):
            assert read_selection_provenance(
                reopened, payload["application_id"], payload["attempt_id"],
            ) is None

        digest_valid_semantic_refusal = json.loads(json.dumps(payload))
        digest_valid_semantic_refusal["fields"][1]["control_id"] = (
            digest_valid_semantic_refusal["fields"][0]["control_id"])
        digest_valid_semantic_refusal["receipt_sha256"] = provenance_digest({
            key: value for key, value in digest_valid_semantic_refusal.items()
            if key != "receipt_sha256"
        })
        assert validate_selection_provenance(
            digest_valid_semantic_refusal,
            application_id=payload["application_id"],
            attempt_id=payload["attempt_id"],
            observation_receipt=receipt,
        ) is None

        tampered = json.loads(json.dumps(payload))
        tampered["fields"][0]["tier"] = "CONTROLLED_FUZZY"
        assert validate_selection_provenance(
            tampered,
            application_id=payload["application_id"],
            attempt_id=payload["attempt_id"],
            observation_receipt=receipt,
        ) is None
    finally:
        reopened.engine.dispose()


def test_selection_provenance_builder_fails_closed_on_unknown_control_binding():
    analysis = json.loads(json.dumps(_ANALYSIS))
    analysis["fields"][1]["name"] = "unexpected"
    assert build_selection_provenance(
        provider="greenhouse",
        analysis=analysis,
        control_required=_CONTROL_REQUIRED,
        application_id="synthetic-app-131",
        attempt_id="synthetic-attempt-131",
        **_HASHES,
    ) is None
    wrong_required = dict(_CONTROL_REQUIRED)
    wrong_required["email"] = False
    assert build_selection_provenance(
        provider="greenhouse",
        analysis=_ANALYSIS,
        control_required=wrong_required,
        application_id="synthetic-app-131",
        attempt_id="synthetic-attempt-131",
        **_HASHES,
    ) is None


@pytest.mark.parametrize(
    "invalid_version",
    [True, False, 1.0, 2.0, "1", None, [], {}],
    ids=["true", "false", "float-one", "float-two", "string", "null", "array", "object"],
)
def test_selection_provenance_requires_integer_schema_discriminator(invalid_version):
    payload = _payload()
    assert payload is not None
    receipt = _observation_receipt(payload)
    args = dict(application_id=payload["application_id"],
                attempt_id=payload["attempt_id"], observation_receipt=receipt)
    assert validate_selection_provenance(payload, **args) == payload
    malformed = json.loads(json.dumps(payload))
    malformed["schema_version"] = invalid_version
    malformed["receipt_sha256"] = provenance_digest({
        key: value for key, value in malformed.items() if key != "receipt_sha256"
    })
    assert validate_selection_provenance(malformed, **args) is None


@pytest.mark.parametrize(
    "invalid_tier",
    [["LABELS"], {"tier": "LABELS"}, 7, True, None],
    ids=["array", "object", "integer", "boolean", "null"],
)
def test_selection_provenance_rejects_malformed_non_text_tiers(invalid_tier):
    payload = _payload()
    assert payload is not None
    receipt = _observation_receipt(payload)
    malformed = json.loads(json.dumps(payload))
    malformed["fields"][0]["tier"] = invalid_tier
    malformed["receipt_sha256"] = provenance_digest({
        key: value for key, value in malformed.items() if key != "receipt_sha256"
    })
    assert validate_selection_provenance(
        malformed,
        application_id=payload["application_id"],
        attempt_id=payload["attempt_id"],
        observation_receipt=receipt,
    ) is None


@pytest.mark.parametrize(
    "malformed",
    [
        "analysis_field_name",
        "analysis_provider",
        "payload_provider_array",
        "payload_tier_array",
        "observed_field_key_array",
    ],
)
def test_selection_provenance_fails_closed_on_non_text_structural_values(malformed):
    analysis = _analysis_for("greenhouse")
    payload = _payload()
    receipt = _observation_receipt(payload)
    if malformed == "analysis_field_name":
        malformed_analysis = json.loads(json.dumps(analysis))
        malformed_analysis["fields"][0]["name"] = ["name"]
        result = build_selection_provenance(
            provider="greenhouse",
            analysis=malformed_analysis,
            control_required=_CONTROL_REQUIRED,
            application_id="synthetic-app-131",
            attempt_id="synthetic-attempt-131",
            **_HASHES,
        )
    elif malformed == "analysis_provider":
        result = build_selection_provenance(
            provider=["greenhouse"],
            analysis=analysis,
            control_required=_CONTROL_REQUIRED,
            application_id="synthetic-app-131",
            attempt_id="synthetic-attempt-131",
            **_HASHES,
        )
    elif malformed == "payload_provider_array":
        malformed_payload = json.loads(json.dumps(payload))
        malformed_payload["provider"] = ["greenhouse"]
        malformed_payload["receipt_sha256"] = provenance_digest({
            key: value for key, value in malformed_payload.items()
            if key != "receipt_sha256"
        })
        result = validate_selection_provenance(
            malformed_payload,
            application_id=payload["application_id"],
            attempt_id=payload["attempt_id"],
            observation_receipt=receipt,
        )
    elif malformed == "payload_tier_array":
        malformed_payload = json.loads(json.dumps(payload))
        malformed_payload["fields"][0]["tier"] = ["LABELS"]
        malformed_payload["receipt_sha256"] = provenance_digest({
            key: value for key, value in malformed_payload.items()
            if key != "receipt_sha256"
        })
        result = validate_selection_provenance(
            malformed_payload,
            application_id=payload["application_id"],
            attempt_id=payload["attempt_id"],
            observation_receipt=receipt,
        )
    else:
        malformed_receipt = json.loads(json.dumps(receipt))
        malformed_receipt["observation"]["fields"][0]["field_key"] = ["name"]
        result = validate_selection_provenance(
            payload,
            application_id=payload["application_id"],
            attempt_id=payload["attempt_id"],
            observation_receipt=malformed_receipt,
        )
    assert result is None


def test_selection_provenance_requires_text_application_and_attempt_ids():
    payload = _payload()
    assert payload is not None
    receipt = _observation_receipt(payload)
    for key in ("application_id", "attempt_id"):
        malformed = json.loads(json.dumps(payload))
        malformed[key] = [payload[key]]
        malformed["receipt_sha256"] = provenance_digest({
            key_: value for key_, value in malformed.items()
            if key_ != "receipt_sha256"
        })
        malformed_receipt = json.loads(json.dumps(receipt))
        malformed_receipt[key] = malformed[key]
        assert validate_selection_provenance(
            malformed,
            application_id=malformed["application_id"],
            attempt_id=malformed["attempt_id"],
            observation_receipt=malformed_receipt,
        ) is None


def test_selection_provenance_validation_refuses_non_serializable_payload():
    payload = _payload()
    assert payload is not None
    receipt = _observation_receipt(payload)
    malformed = json.loads(json.dumps(payload))
    malformed["fields"][0]["tier"] = float("nan")
    assert validate_selection_provenance(
        malformed,
        application_id=payload["application_id"],
        attempt_id=payload["attempt_id"],
        observation_receipt=receipt,
    ) is None
    non_serializable = json.loads(json.dumps(payload))
    non_serializable["fields"][0]["other"] = object()
    assert validate_selection_provenance(
        non_serializable,
        application_id=payload["application_id"],
        attempt_id=payload["attempt_id"],
        observation_receipt=receipt,
    ) is None


def test_record_adapter_evidence_uses_explicit_live_decisions_over_reconstruction(tmp_path):
    witness = _synthetic_witness(tmp_path, analysis=_analysis_for("ashby"))
    store = witness["store"]
    try:
        decisions = tuple(
            (field["name"], "MATCHED",
             "ARIA_ROLES" if field["name"] == "name" else "STABLE_ADAPTER_SELECTORS",
             f"control-{index}", None)
            for index, field in enumerate(witness["analysis"]["fields"])
        )
        revision = _implementation_revision("ashby", witness["adapter"])
        record_adapter_evidence(
            store,
            application=witness["application"],
            route=witness["route"],
            profile=witness["profile"],
            documents=witness["documents"],
            adapter=witness["adapter"],
            native=witness["native"],
            questionnaire=witness["questionnaire"],
            observed=witness["observed"],
            template=witness["template"],
            analysis=witness["analysis"],
            implementation_revision_before=revision,
            implementation_revision_after=revision,
            observed_at_utc=witness["observed_at"],
            attempt_id=witness["attempt_id"],
            request_id=witness["request_id"],
            control_required=_CONTROL_REQUIRED,
            selection_decisions=decisions,
        )
        with store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == witness["request_id"],
            ).values(state="COMPLETED"))
            connection.execute(update(m.attempts).where(
                m.attempts.c.id == witness["attempt_id"],
            ).values(state="DRY_RUN_COMPLETE"))
    finally:
        store.engine.dispose()

    reopened = Store(store.url)
    try:
        provenance = read_selection_provenance(
            reopened, witness["application_id"], witness["attempt_id"])
        assert provenance is not None
        rows = {row["field_key"]: row for row in provenance["fields"]}
        assert rows["name"]["tier"] == "ARIA_ROLES"
        assert all(
            rows[key]["tier"] == "STABLE_ADAPTER_SELECTORS"
            for key in FIELD_KEYS if key != "name"
        )
    finally:
        reopened.engine.dispose()


@pytest.mark.parametrize(("seed_count", "duplicate_attempt"), [
    (1, True),
    (100, False),
    (101, False),
])
def test_selection_provenance_duplicate_or_limit_refuses_observation_receipt(
    tmp_path, seed_count, duplicate_attempt,
):
    witness = _synthetic_witness(tmp_path, analysis=_analysis_for("ashby"))
    store = witness["store"]
    try:
        decisions = tuple(
            (field["name"], "MATCHED", "STABLE_ADAPTER_SELECTORS",
             f"control-{index}", None)
            for index, field in enumerate(witness["analysis"]["fields"])
        )
        with store.engine.begin() as connection:
            for index in range(seed_count):
                connection.execute(insert(m.audit), {
                    "id": f"selection-witness-seeded-{index}-131",
                    "entity_id": witness["application_id"],
                    "action": ACTION,
                    "payload": {
                        "attempt_id": (witness["attempt_id"] if duplicate_attempt
                                       else f"other-attempt-{index}"),
                    },
                    "timestamp": witness["observed_at"],
                })
        revision = _implementation_revision("ashby", witness["adapter"])
        with pytest.raises(ValueError, match="ADAPTER_EVIDENCE_SELECTION_UNAVAILABLE"):
            record_adapter_evidence(
                store,
                application=witness["application"],
                route=witness["route"],
                profile=witness["profile"],
                documents=witness["documents"],
                adapter=witness["adapter"],
                native=witness["native"],
                questionnaire=witness["questionnaire"],
                observed=witness["observed"],
                template=witness["template"],
                analysis=witness["analysis"],
                implementation_revision_before=revision,
                implementation_revision_after=revision,
                observed_at_utc=witness["observed_at"],
                attempt_id=witness["attempt_id"],
                request_id=witness["request_id"],
                control_required=_CONTROL_REQUIRED,
                selection_decisions=decisions,
            )
        assert read_current_adapter_evidence(
            store, witness["application_id"], witness["attempt_id"],
        ) is None
        assert read_selection_provenance(
            store, witness["application_id"], witness["attempt_id"],
        ) is None
    finally:
        store.engine.dispose()


def test_explicit_invalid_decision_binding_refuses_observation_receipt(tmp_path):
    witness = _synthetic_witness(tmp_path, analysis=_analysis_for("ashby"))
    store = witness["store"]
    try:
        revision = _implementation_revision("ashby", witness["adapter"])
        with pytest.raises(ValueError, match="ADAPTER_EVIDENCE_SELECTION_UNAVAILABLE"):
            record_adapter_evidence(
                store,
                application=witness["application"],
                route=witness["route"],
                profile=witness["profile"],
                documents=witness["documents"],
                adapter=witness["adapter"],
                native=witness["native"],
                questionnaire=witness["questionnaire"],
                observed=witness["observed"],
                template=witness["template"],
                analysis=witness["analysis"],
                implementation_revision_before=revision,
                implementation_revision_after=revision,
                observed_at_utc=witness["observed_at"],
                attempt_id=witness["attempt_id"],
                request_id=witness["request_id"],
                control_required=_CONTROL_REQUIRED,
                selection_decisions=(),
            )
        assert read_current_adapter_evidence(
            store, witness["application_id"], witness["attempt_id"],
        ) is None
        assert read_selection_provenance(
            store, witness["application_id"], witness["attempt_id"],
        ) is None
    finally:
        store.engine.dispose()
