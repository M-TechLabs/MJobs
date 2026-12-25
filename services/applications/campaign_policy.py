"""Fail-closed consumption of saved-search campaign document and submit policy."""
from __future__ import annotations

from dataclasses import replace
from collections.abc import Mapping

from sqlalchemy import select

from packages.domain.safety import Policy
from packages.persistence import models as m
from services.discovery.campaign_configuration import (
    effective_campaign_limits,
    validate_campaign_configuration,
)


class CampaignPolicyError(ValueError):
    """A campaign policy could not be safely applied to this profile/application."""


def _campaign_configuration(connection, campaign_id, profile_id):
    if (not isinstance(campaign_id, str) or not campaign_id.strip()
            or not isinstance(profile_id, str) or not profile_id.strip()):
        raise CampaignPolicyError("APPLICATION_CAMPAIGN_POLICY_INVALID")
    row = connection.execute(select(m.search_profiles).where(
        m.search_profiles.c.id == campaign_id,
    ).with_for_update()).mappings().one_or_none()
    if (row is None or row["profile_id"] != profile_id or row["enabled"] is not True
            or not isinstance(row["criteria"], Mapping)):
        raise CampaignPolicyError("APPLICATION_CAMPAIGN_POLICY_UNAVAILABLE")
    criteria = dict(row["criteria"])
    configuration = criteria.get("campaign_configuration")
    if not isinstance(configuration, Mapping):
        raise CampaignPolicyError("APPLICATION_CAMPAIGN_POLICY_UNAVAILABLE")
    effective_criteria = dict(criteria)
    effective_criteria.pop("campaign_configuration", None)
    try:
        validated = validate_campaign_configuration(
            configuration, criteria=effective_criteria, source_ids=row["source_ids"],
        )
    except (TypeError, ValueError):
        raise CampaignPolicyError("APPLICATION_CAMPAIGN_POLICY_INVALID") from None
    return validated


def document_policy_for_campaign(connection, campaign_id, profile_id, *, user_requested):
    """Return the current, enabled policy for an explicitly requested document preparation."""
    if type(user_requested) is not bool:
        raise CampaignPolicyError("APPLICATION_CAMPAIGN_POLICY_INVALID")
    configuration = _campaign_configuration(connection, campaign_id, profile_id)
    policy = configuration.get("document_policy")
    if (not isinstance(policy, Mapping) or policy.get("require_user_review") is not True
            or policy.get("mode") not in {"APPROVED_PROFILE_ONLY", "USER_REQUESTED_REVIEWED_DRAFTS"}):
        raise CampaignPolicyError("APPLICATION_CAMPAIGN_POLICY_INVALID")
    if policy["mode"] == "USER_REQUESTED_REVIEWED_DRAFTS" and not user_requested:
        raise CampaignPolicyError("APPLICATION_CAMPAIGN_USER_REQUEST_REQUIRED")
    return {
        "campaign_id": campaign_id,
        "configuration_version": configuration["configuration_version"],
        "document_policy": dict(policy),
        "limits": dict(configuration["limits"]),
    }


def effective_submission_policy(global_policy: Policy, campaign_limits) -> Policy:
    """Apply campaign hourly, daily, and company caps without raising global caps."""
    if not isinstance(global_policy, Policy) or not isinstance(campaign_limits, Mapping):
        raise CampaignPolicyError("APPLICATION_CAMPAIGN_POLICY_INVALID")
    try:
        limits = effective_campaign_limits(
            campaign_limits,
            {
                "hourly": global_policy.hourly_limit,
                "daily": global_policy.daily_limit,
                "company": global_policy.company_limit,
            },
        )
    except (TypeError, ValueError):
        raise CampaignPolicyError("APPLICATION_CAMPAIGN_POLICY_INVALID") from None
    return replace(
        global_policy,
        hourly_limit=limits["hourly"],
        daily_limit=limits["daily"],
        company_limit=limits["company"],
    )


def submission_policy_for_application(connection, application, global_policy):
    """Read the preparation receipt and intersect its campaign cap with global policy."""
    events = connection.execute(select(m.audit.c.payload).where(
        m.audit.c.entity_id == application["id"],
        m.audit.c.action == "DOCUMENTS_PREPARED",
    ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(101)).scalars().all()
    if not events:
        return global_policy
    if len(events) > 100:
        raise CampaignPolicyError("APPLICATION_CAMPAIGN_POLICY_HISTORY_INVALID")
    preparation = None
    for event in events:
        payload = event if isinstance(event, Mapping) else {}
        candidate = payload.get("preparation_config")
        if isinstance(candidate, Mapping) and candidate.get("campaign_id") is not None:
            preparation = candidate
            break
    if preparation is None:
        return global_policy
    campaign_id = preparation.get("campaign_id")
    try:
        configuration = _campaign_configuration(
            connection, campaign_id, application["profile_id"],
        )
    except CampaignPolicyError:
        raise
    if preparation.get("campaign_configuration_version") != configuration["configuration_version"]:
        raise CampaignPolicyError("APPLICATION_CAMPAIGN_POLICY_CHANGED")
    return effective_submission_policy(global_policy, configuration["limits"])


__all__ = [
    "CampaignPolicyError", "document_policy_for_campaign",
    "effective_submission_policy", "submission_policy_for_application",
]
