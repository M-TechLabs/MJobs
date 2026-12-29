"""Synthetic campaign-linked refusal survives store reopen (MJ-REQ-150 / #459)."""
from sqlalchemy import func, select, update

from packages.domain.safety import Policy
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.campaign_policy import submission_policy_for_application
from services.discovery.search_profiles import get_search_profile, save_search_profile
from tests.integration import test_live_submission_intent_admission as fixture_support


def test_campaign_inherits_global_opt_out_and_sensitive_review_after_reopen():
    fixture = fixture_support.LiveSubmissionIntentAdmissionTests()
    fixture.setUp()
    try:
        save_search_profile(fixture.store, {
            "id": "synthetic-campaign", "profile_id": "fixture", "name": "Synthetic",
            "enabled": True, "include_titles": ["Systems Engineer"], "source_ids": [],
            "campaign_configuration": {"limits": {"hourly": 2, "daily": 4, "company": 1}},
        })
        campaign = get_search_profile(fixture.store, "synthetic-campaign")
        version = campaign["criteria"]["campaign_configuration"]["configuration_version"]
        fixture.grant()
        with fixture.store.engine.begin() as connection:
            receipt = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == fixture.application_id,
                m.audit.c.action == "DOCUMENTS_PREPARED",
            ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc())).mappings().first()
            payload = dict(receipt["payload"])
            config = dict(payload.get("preparation_config", {}))
            config.update(campaign_id="synthetic-campaign", campaign_configuration_version=version)
            payload["preparation_config"] = config
            connection.execute(update(m.audit).where(m.audit.c.id == receipt["id"]).values(payload=payload))
            preflight = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == fixture.application_id,
                m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
            )).mappings().one()
            payload = dict(preflight["payload"])
            payload["answer_review"] = [{"review_required": True}]
            connection.execute(update(m.audit).where(m.audit.c.id == preflight["id"]).values(payload=payload))
        fixture.store.engine.dispose()
        fixture.store = Store(fixture.store.url)
        with fixture.store.engine.connect() as connection:
            before = tuple(connection.execute(select(func.count()).select_from(table)).scalar_one()
                           for table in (m.attempts, m.operations))
        global_policy = Policy(external_submissions_enabled=False, minimum_match=97,
                               minimum_confidence=98)
        with fixture.store.engine.connect() as connection:
            effective = submission_policy_for_application(
                connection, fixture.store.application(fixture.application_id), global_policy)
        assert not effective.external_submissions_enabled
        assert (effective.minimum_match, effective.minimum_confidence) == (97, 98)
        assert (effective.hourly_limit, effective.daily_limit, effective.company_limit) == (2, 4, 1)
        decision = fixture.authorize(policy=global_policy)
        assert not decision.allowed
        assert "EXTERNAL_SUBMISSION_DISABLED" in decision.reasons
        assert "SENSITIVE_REVIEW_REQUIRED" in decision.reasons
        # A synthetic enabled policy isolates the sensitive-review refusal. It
        # still cannot authorize an operation and does not send a submission.
        review_decision = fixture.authorize(policy=Policy(external_submissions_enabled=True))
        assert not review_decision.allowed
        assert "SENSITIVE_REVIEW_REQUIRED" in review_decision.reasons
        with fixture.store.engine.connect() as connection:
            after = tuple(connection.execute(select(func.count()).select_from(table)).scalar_one()
                          for table in (m.attempts, m.operations))
        assert after == before
        assert fixture.consumption_count() == 0
        assert fixture.store.application(fixture.application_id)["state"] == "READY_TO_SUBMIT"
        fixture.route_probe.assert_not_called()
    finally:
        fixture.tearDown()
        fixture.doCleanups()
