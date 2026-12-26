"""Local public-board payloads for the same previously linked canonical job."""

from unittest.mock import patch

from packages.persistence import models as m
from packages.persistence.store import identity, now, upsert
from services.company_discovery.ats_enrollment import enroll_public_ats
from services.company_discovery.domains import (
    record_company_domain,
    record_company_name_confirmation,
)
from services.company_discovery.public_resolution import resolve_public_company
from services.discovery.sources.greenhouse import Greenhouse
from services.discovery.sources.lever import Lever

EMPLOYER = "https://acme.test"
COMPANY_ID = "company-148-enrolled"
COMPANY_NAME = "Distinct Channel Co"
JOB_ID = identity("distinct-channels-148", "platform-engineer")
TITLE = "Platform Engineer 148"
DESCRIPTION = "Build synthetic Python and SQL services."
LEVER_REQUISITION = "123e4567-e89b-12d3-a456-426614174000"
GREENHOUSE_URL = "https://job-boards.greenhouse.io/acme/jobs/424242"
LEVER_URL = f"https://jobs.lever.co/acme/{LEVER_REQUISITION}"
GREENHOUSE_ROUTE = "route-gh-148-enrolled"
LEVER_ROUTE = "route-lever-148-enrolled"
ROUTES = {
    GREENHOUSE_ROUTE: ("greenhouse", "acme", "424242", GREENHOUSE_URL),
    LEVER_ROUTE: ("lever", "global:acme", LEVER_REQUISITION, LEVER_URL),
}


def seed_linked_job(store, profile_id, routes):
    # The fixture supplies the prior same-vacancy association. Enrollment
    # supplies the tenant authority and imports the current native postings.
    with store.engine.begin() as connection:
        upsert(connection, m.companies, {
            "id": COMPANY_ID, "name": COMPANY_NAME, "domain": "acme.test",
        })
        upsert(connection, m.jobs, {
            "id": JOB_ID, "company_id": COMPANY_ID, "requisition": "424242",
            "title": TITLE, "description": DESCRIPTION, "skills": ["Python", "SQL"],
            "location": "Remote", "remote_type": "REMOTE", "attributes": {},
        })
        for route_id, (provider, tenant, requisition, url) in routes.items():
            upsert(connection, m.routes, {
                "id": route_id, "job_id": JOB_ID, "company_id": COMPANY_ID,
                "provider": provider, "tenant": tenant, "requisition": requisition,
                "url": url,
            })
    record_company_domain(
        store, COMPANY_ID, EMPLOYER, "VERIFIED_EXISTING_DOMAIN",
        ["synthetic employer domain review"],
    )
    with store.engine.begin() as connection:
        record_company_name_confirmation(
            connection, profile_id, COMPANY_ID, COMPANY_NAME, JOB_ID, now(),
        )


def enroll_channel_boards(store, profile_id):
    candidate = {"company_name": COMPANY_NAME, "company_website": EMPLOYER}
    resolved = resolve_public_company(store, candidate)

    def greenhouse(board, suffix, params=None):
        if board.tenant != "acme":
            raise AssertionError(f"Unexpected Greenhouse tenant {board.tenant}")
        if suffix == "" and params is None:
            return {"name": COMPANY_NAME}
        if suffix == "/jobs" and params == {"content": "true"}:
            return {"jobs": [{
                "id": 424242, "title": TITLE, "content": DESCRIPTION,
                "location": {"name": "Remote"}, "absolute_url": GREENHOUSE_URL,
            }]}
        raise AssertionError(f"Unexpected Greenhouse inventory request {suffix}, {params}")

    def lever(board, suffix, params=None):
        if board.tenant != "global:acme" or suffix or params.get("skip") != 0:
            raise AssertionError(f"Unexpected Lever inventory request {board.tenant}, {suffix}, {params}")
        return [{
            "id": LEVER_REQUISITION, "text": TITLE, "descriptionPlain": DESCRIPTION,
            "categories": {"location": "Remote"}, "workplaceType": "remote",
            "hostedUrl": LEVER_URL, "applyUrl": f"{LEVER_URL}/apply",
        }]

    with patch.object(Greenhouse, "_get", greenhouse), patch.object(Lever, "_get", lever):
        return [
            enroll_public_ats(
                store, candidate, resolved, f"{EMPLOYER}/careers/{provider}",
                f'<a href="{board_url}">Open jobs</a>', profile_id=profile_id,
                check=lambda: None, provider=provider,
            )
            for provider, board_url in (
                ("greenhouse", "https://job-boards.greenhouse.io/acme"),
                ("lever", "https://jobs.lever.co/acme"),
            )
        ]
