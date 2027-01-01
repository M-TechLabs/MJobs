"""Sustained bounded-inbox restart and durable replay regression for #461.

Three separate headless Python processes share one temporary SQLite database.
The fixture keeps an eligible material-change job inside a bounded daily batch,
records REVIEWED and SNOOZED decisions, pushes a second profile's decided job
out of the bounded candidate scan, then proves across two fresh processes that:

* the limit-bounded batch still returns deterministic cutoffs and evidence;
* decisions persist and replay idempotently after real process restarts;
* replay still reads back a durable decision after its job leaves the bounded
  candidate scan, while new requests are refused with the exact eligibility or
  selection code; and
* no application, operation, document, attempt, notification or provider side
  effect occurs.
"""

import json
import os
from pathlib import Path
import subprocess
import sys

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store, identity


ROOT = Path(__file__).resolve().parents[2]
DAY = "2026-12-14"
TIMEZONE = "America/Chicago"
AS_OF = "2026-12-14T20:00:00+00:00"
SNOOZE_UNTIL = "2026-12-15T06:00:00+00:00"
TARGET_JOB = "sustained-target"
PEER_JOB = "sustained-peer-28"
VISIBLE_PROFILE = "sustained-visible"
DEPARTED_PROFILE = "sustained-depart"
EMPTY_PROFILE = "sustained-empty"
REVIEW_REQUEST = "sustained-review-1"
SNOOZE_REQUEST = "sustained-snooze-1"
PEER_REQUEST = "sustained-peer-review-1"
EXPECTED_CUTOFF_START = "2026-12-14T06:00:00+00:00"
EXPECTED_CUTOFF_END = "2026-12-14T20:00:00+00:00"
PEER_COUNT = 29
FLOOD_COUNT = 500


_CHILD_SCRIPT = r'''
import copy
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

phase, database_url, output_dir = sys.argv[1:4]

from fastapi.testclient import TestClient
from sqlalchemy import select

import apps.api.daily_review_inbox_routes as inbox_routes
from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from tests.integration.test_spine import PROFILE


DAY = "2026-12-14"
TIMEZONE = "America/Chicago"
AS_OF = "2026-12-14T20:00:00+00:00"
SNOOZE_UNTIL = "2026-12-15T06:00:00+00:00"
TARGET_JOB = "sustained-target"
PEER_JOB = "sustained-peer-28"
VISIBLE_PROFILE = "sustained-visible"
DEPARTED_PROFILE = "sustained-depart"
EMPTY_PROFILE = "sustained-empty"
REVIEW_REQUEST = "sustained-review-1"
SNOOZE_REQUEST = "sustained-snooze-1"
PEER_REQUEST = "sustained-peer-review-1"
EXPECTED_CUTOFF_START = "2026-12-14T06:00:00+00:00"
EXPECTED_CUTOFF_END = "2026-12-14T20:00:00+00:00"
PEER_COUNT = 29
FLOOD_COUNT = 500
NOW = datetime.fromisoformat(AS_OF)
MOCK_ORIGIN = "http://127.0.0.1:1"


class _FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW if tz is None else NOW.astimezone(tz)


_original_source_evidence = inbox_routes._source_evidence


def _bounded_source_evidence(store, row, profile_id):
    if profile_id == DEPARTED_PROFILE and str(row.get("id", "")).startswith("sustained-flood-"):
        return []
    return _original_source_evidence(store, row, profile_id)


def _rows(store, table, *, where=None):
    with store.engine.connect() as connection:
        statement = select(table)
        if where is not None:
            statement = statement.where(where)
        order = list(table.primary_key.columns) or list(table.columns)
        return [dict(row) for row in connection.execute(statement.order_by(*order)).mappings()]


def _business_state(store):
    return {
        "profiles": _rows(store, m.profiles),
        "profile_versions": _rows(store, m.profile_versions),
        "facts": _rows(store, m.facts),
        "companies": _rows(store, m.companies),
        "jobs": _rows(store, m.jobs),
        "routes": _rows(store, m.routes),
        "postings": _rows(store, m.postings),
        "matches": _rows(store, m.matches),
        "applications": _rows(store, m.applications),
        "operations": _rows(store, m.operations),
        "documents": _rows(store, m.documents),
        "attempts": _rows(store, m.attempts),
        "non_decision_audit": _rows(
            store, m.audit, where=(m.audit.c.action != "DAILY_REVIEW_DECISION"),
        ),
    }


def _decision_events(store):
    return _rows(store, m.audit, where=(m.audit.c.action == "DAILY_REVIEW_DECISION"))


def _assert_empty_side_effects(store):
    assert _rows(store, m.applications) == []
    assert _rows(store, m.operations) == []
    assert _rows(store, m.documents) == []
    assert _rows(store, m.attempts) == []


def _seed_fixture(store):
    for profile_id, name in (
        (VISIBLE_PROFILE, "Sustained Visible Profile"),
        (DEPARTED_PROFILE, "Sustained Depart Profile"),
        (EMPTY_PROFILE, "Sustained Empty Profile"),
    ):
        profile = copy.deepcopy(PROFILE)
        profile.update({
            "id": profile_id,
            "name": name,
            "email": f"{profile_id}@example.invalid",
        })
        store.save_profile(profile)
    profiles = {profile_id: store.profile(profile_id)
                for profile_id in (VISIBLE_PROFILE, DEPARTED_PROFILE, EMPTY_PROFILE)}
    assert profiles[VISIBLE_PROFILE]["version"] != profiles[DEPARTED_PROFILE]["version"]

    def add_job(connection, job_id, *, title, score=None, match_at=None,
                profile_ids=(), postings=True):
        connection.execute(m.jobs.insert(), {
            "id": job_id,
            "company_id": "sustained-company",
            "requisition": f"{job_id}-req",
            "title": title,
            "description": f"Synthetic sustained role {job_id}.",
            "skills": ["Python"],
            "location": "Remote",
            "remote_type": "REMOTE",
            "attributes": {},
        })
        connection.execute(m.routes.insert(), {
            "id": f"{job_id}-route",
            "job_id": job_id,
            "company_id": "sustained-company",
            "provider": "fixture",
            "tenant": "fixture",
            "requisition": f"{job_id}-req",
            "url": f"https://jobs.example.invalid/{job_id}",
        })
        if postings:
            connection.execute(m.postings.insert(), {
                "id": f"{job_id}-posting",
                "job_id": job_id,
                "source": "Sustained Board",
                "source_job_id": f"{job_id}-source",
                "source_url": f"https://jobs.example.invalid/{job_id}",
                "application_url": f"https://jobs.example.invalid/{job_id}",
                "raw": {"posted_at": DAY},
                "fetched_at": "2026-12-14T14:00:00Z",
            })
        for profile_id in profile_ids:
            version = profiles[profile_id]["version"]
            connection.execute(m.matches.insert(), {
                "id": f"{job_id}-match-{profile_id}",
                "job_id": job_id,
                "profile_id": profile_id,
                "profile_version": version,
                "score": score,
                "missing": ["salary not provided"],
                "components": {"matched": ["Python matches approved evidence"]},
            })
            if match_at is not None:
                connection.execute(m.audit.insert(), {
                    "id": identity(
                        "profile-audit", "MATCH_SCORED", profile_id, job_id, version,
                    ),
                    "entity_id": profile_id,
                    "action": "MATCH_SCORED",
                    "payload": {"job_id": job_id, "profile_version": version},
                    "timestamp": match_at,
                })

    with store.engine.begin() as connection:
        connection.execute(m.companies.insert(), {
            "id": "sustained-company",
            "name": "Sustained Synthetic Employer",
            "domain": "example.invalid",
            "parent_company_id": None,
            "relationship_type": None,
        })
        add_job(
            connection, TARGET_JOB, title="Sustained Material Change Role", score=90,
            match_at="2026-12-13T12:00:00+00:00",
            profile_ids=(VISIBLE_PROFILE, DEPARTED_PROFILE),
        )
        for index in range(PEER_COUNT):
            add_job(
                connection, f"sustained-peer-{index:02d}",
                title=f"Sustained Peer Role {index:02d}",
                score=50 - index,
                match_at=f"2026-12-14T15:{index:02d}:00+00:00",
                profile_ids=(VISIBLE_PROFILE, DEPARTED_PROFILE),
            )
        connection.execute(m.job_description_revisions.insert(), [
            {
                "id": identity("job-description", TARGET_JOB, sequence),
                "job_id": TARGET_JOB,
                "sequence": sequence,
                "candidate_id": None,
                "description_hash": str(sequence) * 64,
                "material_hash": str(sequence) * 64,
                "description": f"Sustained target revision {sequence}",
                "salary": {},
                "location": None,
                "remote_policy": {},
                "observed_at": None,
                "recorded_at": recorded_at,
            }
            for sequence, recorded_at in (
                (1, "2026-12-13T11:00:00+00:00"),
                (2, "2026-12-14T16:00:00+00:00"),
            )
        ])


def _flood_departed_scan(store):
    version = store.profile(DEPARTED_PROFILE)["version"]
    jobs, routes, matches, audits = [], [], [], []
    for index in range(FLOOD_COUNT):
        job_id = f"sustained-flood-{index:03d}"
        jobs.append({
            "id": job_id,
            "company_id": "sustained-company",
            "requisition": f"{job_id}-req",
            "title": f"Sustained Flood Role {index:03d}",
            "description": f"Synthetic flood role {job_id}.",
            "skills": ["Python"],
            "location": "Remote",
            "remote_type": "REMOTE",
            "attributes": {},
        })
        routes.append({
            "id": f"{job_id}-route",
            "job_id": job_id,
            "company_id": "sustained-company",
            "provider": "fixture",
            "tenant": "fixture",
            "requisition": f"{job_id}-req",
            "url": f"https://jobs.example.invalid/{job_id}",
        })
        matches.append({
            "id": f"{job_id}-match-{DEPARTED_PROFILE}",
            "job_id": job_id,
            "profile_id": DEPARTED_PROFILE,
            "profile_version": version,
            "score": 100,
            "missing": [],
            "components": {"matched": ["Python"]},
        })
        audits.append({
            "id": identity(
                "profile-audit", "MATCH_SCORED", DEPARTED_PROFILE, job_id, version,
            ),
            "entity_id": DEPARTED_PROFILE,
            "action": "MATCH_SCORED",
            "payload": {"job_id": job_id, "profile_version": version},
            "timestamp": "2026-12-14T13:00:00+00:00",
        })
    with store.engine.begin() as connection:
        connection.execute(m.jobs.insert(), jobs)
        connection.execute(m.routes.insert(), routes)
        connection.execute(m.matches.insert(), matches)
        connection.execute(m.audit.insert(), audits)


def _inbox(client, profile_id, *, limit=25):
    response = client.get(
        f"/profiles/{profile_id}/daily-review-inbox",
        params={"day": DAY, "timezone": TIMEZONE, "limit": limit},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _decision(client, profile_id, *, job_id, status, request_id, profile_version,
              snooze=None):
    body = {
        "status": status,
        "request_id": request_id,
        "expected_profile_version": profile_version,
        "day": DAY,
        "timezone": TIMEZONE,
    }
    if snooze is not None:
        body["snooze_until"] = snooze
    return client.put(
        f"/profiles/{profile_id}/daily-review-inbox/{job_id}/decision",
        json=body,
    )


def _batch_summary(batch):
    ids = [item["job_id"] for item in batch["items"]]
    return {
        "day": batch["day"],
        "timezone": batch["timezone"],
        "cutoff_start": batch["cutoff_start"],
        "cutoff_end": batch["cutoff_end"],
        "profile_version": batch["profile_version"],
        "item_count": len(ids),
        "first_ids": ids[:3],
        "last_ids": ids[-3:],
        "contains_target": TARGET_JOB in ids,
        "contains_peer": PEER_JOB in ids,
        "kinds": sorted({item["kind"] for item in batch["items"]}),
        "has_more": batch["has_more"],
        "candidate_scan_truncated": batch["candidate_scan_truncated"],
    }


def _target_item(batch):
    matches = [item for item in batch["items"] if item["job_id"] == TARGET_JOB]
    assert len(matches) == 1, batch
    item = matches[0]
    return {
        "job_id": item["job_id"],
        "kind": item["kind"],
        "event_at": item["event_at"],
        "match_rationale": item["match_rationale"],
        "source_evidence": item["source_evidence"],
        "unknowns": item["unknowns"],
        "decision": item["decision"],
    }


def _assert_cutoff(batch):
    assert batch["day"] == DAY, batch
    assert batch["timezone"] == TIMEZONE, batch
    assert batch["cutoff_start"] == EXPECTED_CUTOFF_START, batch
    assert batch["cutoff_end"] == EXPECTED_CUTOFF_END, batch


def _assert_error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["detail"]["code"] == code, response.text


def _initial_summaries(client):
    summaries = {}
    for profile_id in (VISIBLE_PROFILE, DEPARTED_PROFILE, EMPTY_PROFILE):
        batch = _inbox(client, profile_id)
        _assert_cutoff(batch)
        summaries[profile_id] = _batch_summary(batch)
    assert summaries[VISIBLE_PROFILE]["item_count"] == 25
    assert summaries[VISIBLE_PROFILE]["has_more"] is True
    assert summaries[VISIBLE_PROFILE]["contains_target"] is True
    assert summaries[VISIBLE_PROFILE]["contains_peer"] is True
    assert summaries[VISIBLE_PROFILE]["candidate_scan_truncated"] is False
    assert summaries[VISIBLE_PROFILE]["kinds"] == ["MATERIAL_CHANGE", "NEW_MATCH"]
    assert summaries[DEPARTED_PROFILE]["item_count"] == 25
    assert summaries[DEPARTED_PROFILE]["has_more"] is True
    assert summaries[DEPARTED_PROFILE]["contains_target"] is True
    assert summaries[DEPARTED_PROFILE]["candidate_scan_truncated"] is False
    assert summaries[EMPTY_PROFILE]["item_count"] == 0
    assert summaries[EMPTY_PROFILE]["has_more"] is False
    assert summaries[EMPTY_PROFILE]["candidate_scan_truncated"] is False
    return summaries


def _run_write(store, client):
    baseline = _business_state(store)
    assert _decision_events(store) == []
    initial = _initial_summaries(client)
    target_item = _target_item(_inbox(client, VISIBLE_PROFILE))
    assert target_item == {
        "job_id": TARGET_JOB,
        "kind": "MATERIAL_CHANGE",
        "event_at": "2026-12-14T16:00:00+00:00",
        "match_rationale": ["Python matches approved evidence"],
        "source_evidence": [{
            "source": "Sustained Board",
            "url": "https://jobs.example.invalid/sustained-target",
            "posted_at": DAY,
        }],
        "unknowns": ["salary not provided"],
        "decision": None,
    }, target_item
    expanded = _inbox(client, VISIBLE_PROFILE, limit=100)
    assert expanded["has_more"] is False
    assert len(expanded["items"]) == 1 + PEER_COUNT
    assert "sustained-peer-28" in [item["job_id"] for item in expanded["items"]]

    visible_version = initial[VISIBLE_PROFILE]["profile_version"]
    departed_version = initial[DEPARTED_PROFILE]["profile_version"]
    reviewed = _decision(
        client, VISIBLE_PROFILE, job_id=TARGET_JOB, status="REVIEWED",
        request_id=REVIEW_REQUEST, profile_version=visible_version,
    )
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["status"] == "REVIEWED"
    reviewed_replay = _decision(
        client, VISIBLE_PROFILE, job_id=TARGET_JOB, status="REVIEWED",
        request_id=REVIEW_REQUEST, profile_version=visible_version,
    )
    assert reviewed_replay.status_code == 200, reviewed_replay.text
    assert reviewed_replay.json() == reviewed.json()

    snoozed = _decision(
        client, DEPARTED_PROFILE, job_id=TARGET_JOB, status="SNOOZED",
        request_id=SNOOZE_REQUEST, profile_version=departed_version,
        snooze=SNOOZE_UNTIL,
    )
    assert snoozed.status_code == 200, snoozed.text
    assert snoozed.json()["status"] == "SNOOZED"
    snoozed_replay = _decision(
        client, DEPARTED_PROFILE, job_id=TARGET_JOB, status="SNOOZED",
        request_id=SNOOZE_REQUEST, profile_version=departed_version,
        snooze=SNOOZE_UNTIL,
    )
    assert snoozed_replay.status_code == 200, snoozed_replay.text
    assert snoozed_replay.json() == snoozed.json()
    assert len(_decision_events(store)) == 2
    assert _business_state(store) == baseline

    _flood_departed_scan(store)
    flooded_baseline = _business_state(store)
    visible_after = _inbox(client, VISIBLE_PROFILE)
    departed_after = _inbox(client, DEPARTED_PROFILE)
    _assert_cutoff(visible_after)
    _assert_cutoff(departed_after)
    visible_summary = _batch_summary(visible_after)
    departed_summary = _batch_summary(departed_after)
    assert visible_summary["item_count"] == 25
    assert visible_summary["has_more"] is True
    assert visible_summary["contains_target"] is False
    assert visible_summary["candidate_scan_truncated"] is False
    assert departed_summary["item_count"] == 25
    assert departed_summary["has_more"] is True
    assert departed_summary["contains_target"] is False
    assert departed_summary["candidate_scan_truncated"] is True

    not_selected = _decision(
        client, VISIBLE_PROFILE, job_id=TARGET_JOB, status="REVIEWED",
        request_id="sustained-new-visible", profile_version=visible_version,
    )
    _assert_error(not_selected, 404, "DAILY_REVIEW_JOB_NOT_SELECTED")
    not_eligible = _decision(
        client, DEPARTED_PROFILE, job_id=TARGET_JOB, status="REVIEWED",
        request_id="sustained-new-departed", profile_version=departed_version,
    )
    _assert_error(not_eligible, 404, "DAILY_REVIEW_JOB_NOT_ELIGIBLE")
    departed_replay = _decision(
        client, DEPARTED_PROFILE, job_id=TARGET_JOB, status="SNOOZED",
        request_id=SNOOZE_REQUEST, profile_version=departed_version,
        snooze=SNOOZE_UNTIL,
    )
    assert departed_replay.status_code == 200, departed_replay.text
    assert departed_replay.json() == snoozed.json()
    conflict_visible = _decision(
        client, VISIBLE_PROFILE, job_id=TARGET_JOB, status="SNOOZED",
        request_id=REVIEW_REQUEST, profile_version=visible_version,
        snooze=SNOOZE_UNTIL,
    )
    _assert_error(conflict_visible, 409, "DAILY_REVIEW_REQUEST_CONFLICT")
    conflict_departed = _decision(
        client, DEPARTED_PROFILE, job_id=TARGET_JOB, status="REVIEWED",
        request_id=SNOOZE_REQUEST, profile_version=departed_version,
    )
    _assert_error(conflict_departed, 409, "DAILY_REVIEW_REQUEST_CONFLICT")
    events = _decision_events(store)
    assert len(events) == 2, events
    assert _business_state(store) == flooded_baseline
    _assert_empty_side_effects(store)
    assert store.assert_workspace_mode("FIXTURE") is None
    workspace_mode = store.workspace_status()["operation_mode"]
    assert workspace_mode == "FIXTURE"
    return {
        "phase": "write",
        "pid": os.getpid(),
        "workspace_mode": workspace_mode,
        "initial": initial,
        "target_item": target_item,
        "visible_after": visible_summary,
        "departed_after": departed_summary,
        "reviewed": reviewed.json(),
        "reviewed_replay": reviewed_replay.json(),
        "snoozed": snoozed.json(),
        "snoozed_replay": snoozed_replay.json(),
        "departed_replay": departed_replay.json(),
        "profile_versions": {
            VISIBLE_PROFILE: visible_version,
            DEPARTED_PROFILE: departed_version,
        },
        "decision_events": events,
        "business_state_unchanged": True,
    }


def _replay_and_summarize(client, store):
    summaries = {}
    cutoffs = {}
    for profile_id in (VISIBLE_PROFILE, DEPARTED_PROFILE, EMPTY_PROFILE):
        batch = _inbox(client, profile_id)
        _assert_cutoff(batch)
        summaries[profile_id] = _batch_summary(batch)
        cutoffs[profile_id] = {
            key: batch[key] for key in ("day", "timezone", "cutoff_start", "cutoff_end")
        }
    repeated = _inbox(client, VISIBLE_PROFILE)
    assert _batch_summary(repeated) == summaries[VISIBLE_PROFILE]
    return summaries, cutoffs


def _replay_decisions(client, store, *, complete_peer):
    events_before = _decision_events(store)
    result = {}
    for profile_id, job_id, status, request_id, snooze in (
        (VISIBLE_PROFILE, TARGET_JOB, "REVIEWED", REVIEW_REQUEST, None),
        (DEPARTED_PROFILE, TARGET_JOB, "SNOOZED", SNOOZE_REQUEST, SNOOZE_UNTIL),
    ):
        version = store.profile(profile_id)["version"]
        replay = _decision(
            client, profile_id, job_id=job_id, status=status,
            request_id=request_id, profile_version=version, snooze=snooze,
        )
        assert replay.status_code == 200, replay.text
        result[f"{profile_id}-replay"] = replay.json()
        conflict = _decision(
            client, profile_id, job_id=job_id,
            status="REVIEWED" if status == "SNOOZED" else "SNOOZED",
            request_id=request_id, profile_version=version,
            snooze=None if status == "SNOOZED" else SNOOZE_UNTIL,
        )
        _assert_error(conflict, 409, "DAILY_REVIEW_REQUEST_CONFLICT")
        result[f"{profile_id}-conflict"] = conflict.status_code
    visible_version = store.profile(VISIBLE_PROFILE)["version"]
    departed_version = store.profile(DEPARTED_PROFILE)["version"]
    _assert_error(
        _decision(
            client, VISIBLE_PROFILE, job_id=TARGET_JOB, status="REVIEWED",
            request_id="sustained-new-visible-2", profile_version=visible_version,
        ),
        404, "DAILY_REVIEW_JOB_NOT_SELECTED",
    )
    _assert_error(
        _decision(
            client, DEPARTED_PROFILE, job_id=TARGET_JOB, status="REVIEWED",
            request_id="sustained-new-departed-2", profile_version=departed_version,
        ),
        404, "DAILY_REVIEW_JOB_NOT_ELIGIBLE",
    )
    if complete_peer:
        peer = _decision(
            client, VISIBLE_PROFILE, job_id=PEER_JOB, status="REVIEWED",
            request_id=PEER_REQUEST, profile_version=visible_version,
        )
        assert peer.status_code == 200, peer.text
        result["peer_reviewed"] = peer.json()
        peer_replay = _decision(
            client, VISIBLE_PROFILE, job_id=PEER_JOB, status="REVIEWED",
            request_id=PEER_REQUEST, profile_version=visible_version,
        )
        assert peer_replay.status_code == 200, peer_replay.text
        assert peer_replay.json() == peer.json()
        result["peer_replay"] = peer_replay.json()
        result["peer_conflict"] = _decision(
            client, VISIBLE_PROFILE, job_id=PEER_JOB, status="SNOOZED",
            request_id=PEER_REQUEST, profile_version=visible_version,
            snooze=SNOOZE_UNTIL,
        ).status_code
        assert result["peer_conflict"] == 409
        assert len(_decision_events(store)) == len(events_before) + 1
    else:
        peer_replay = _decision(
            client, VISIBLE_PROFILE, job_id=PEER_JOB, status="REVIEWED",
            request_id=PEER_REQUEST, profile_version=visible_version,
        )
        assert peer_replay.status_code == 200, peer_replay.text
        result["peer_replay"] = peer_replay.json()
    return result


def _run_reopen(store, client, *, complete_peer):
    before = _business_state(store)
    prior_events = len(_decision_events(store))
    summaries, cutoffs = _replay_and_summarize(client, store)
    assert summaries[VISIBLE_PROFILE]["item_count"] == 25
    assert summaries[VISIBLE_PROFILE]["has_more"] is True
    assert summaries[VISIBLE_PROFILE]["contains_target"] is False
    assert summaries[VISIBLE_PROFILE]["contains_peer"] is complete_peer
    assert summaries[VISIBLE_PROFILE]["candidate_scan_truncated"] is False
    assert summaries[DEPARTED_PROFILE]["item_count"] == 25
    assert summaries[DEPARTED_PROFILE]["has_more"] is True
    assert summaries[DEPARTED_PROFILE]["contains_target"] is False
    assert summaries[DEPARTED_PROFILE]["candidate_scan_truncated"] is True
    assert summaries[EMPTY_PROFILE]["item_count"] == 0
    assert summaries[EMPTY_PROFILE]["has_more"] is False
    replays = _replay_decisions(client, store, complete_peer=complete_peer)
    expected_events = prior_events + (1 if complete_peer else 0)
    events = _decision_events(store)
    assert len(events) == expected_events, events
    assert _business_state(store) == before
    _assert_empty_side_effects(store)
    assert store.assert_workspace_mode("FIXTURE") is None
    workspace_mode = store.workspace_status()["operation_mode"]
    assert workspace_mode == "FIXTURE"
    return {
        "phase": phase,
        "pid": os.getpid(),
        "workspace_mode": workspace_mode,
        "summaries": summaries,
        "cutoffs": cutoffs,
        "replays": replays,
        "decision_events": events,
        "business_state_unchanged": True,
    }


def main():
    if phase == "write":
        if Path(database_url.removeprefix("sqlite:///")).exists():
            raise AssertionError("write phase requires a fresh database file")
        store = Store(database_url)
        try:
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            _seed_fixture(store)
            with patch(
                "smtplib.SMTP_SSL",
                side_effect=AssertionError("email delivery must not run"),
            ), patch(
                "smtplib.SMTP",
                side_effect=AssertionError("email delivery must not run"),
            ), patch(
                "services.notifications.runner.run_once",
                side_effect=AssertionError("notification delivery must not run"),
            ), patch(
                "services.notifications.providers.create_provider",
                side_effect=AssertionError("notification provider must not run"),
            ), patch(
                "apps.api.daily_review_inbox_routes.datetime", _FrozenDateTime,
            ), patch(
                "apps.api.daily_review_inbox_routes._source_evidence",
                _bounded_source_evidence,
            ):
                app = create_app(
                    store, MOCK_ORIGIN, output_dir, operation_mode="FIXTURE",
                )
                with TestClient(app) as client:
                    result = _run_write(store, client)
        finally:
            store.engine.dispose()
    elif phase in {"reopen", "reopen_again"}:
        store = Store(database_url)
        try:
            assert store.assert_workspace_mode("FIXTURE") is None
            workspace_status = store.workspace_status()
            assert workspace_status["state"] == "ACTIVE"
            assert workspace_status["operation_mode"] == "FIXTURE"
            with patch(
                "smtplib.SMTP_SSL",
                side_effect=AssertionError("email delivery must not run"),
            ), patch(
                "smtplib.SMTP",
                side_effect=AssertionError("email delivery must not run"),
            ), patch(
                "services.notifications.runner.run_once",
                side_effect=AssertionError("notification delivery must not run"),
            ), patch(
                "services.notifications.providers.create_provider",
                side_effect=AssertionError("notification provider must not run"),
            ), patch(
                "apps.api.daily_review_inbox_routes.datetime", _FrozenDateTime,
            ), patch(
                "apps.api.daily_review_inbox_routes._source_evidence",
                _bounded_source_evidence,
            ):
                app = create_app(
                    store, MOCK_ORIGIN, output_dir, operation_mode="FIXTURE",
                )
                with TestClient(app) as client:
                    result = _run_reopen(
                        store, client, complete_peer=(phase == "reopen"),
                    )
        finally:
            store.engine.dispose()
    else:
        raise AssertionError(f"unsupported phase: {phase}")
    print("RESULT: " + json.dumps(result, sort_keys=True), flush=True)


main()
'''


def _child_environment():
    environment = {
        **{
            key: os.environ[key]
            for key in (
                "PATH", "SYSTEMROOT", "SystemDrive", "WINDIR", "TEMP", "TMP",
                "LOCALAPPDATA", "APPDATA", "PYTHONPATH",
            )
            if key in os.environ
        },
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "MJOBS_OPERATION_MODE": "FIXTURE",
        "MJOBS_NOTIFICATIONS_ENABLED": "0",
    }
    existing = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = (
        str(ROOT) if not existing else str(ROOT) + os.pathsep + existing
    )
    return environment


def _run_child(phase, database_url, root, *, timeout=90):
    arguments = [
        sys.executable,
        "-B",
        "-c",
        _CHILD_SCRIPT,
        phase,
        database_url,
        str(root),
    ]
    process = subprocess.Popen(
        arguments,
        cwd=ROOT,
        env=_child_environment(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                stdout, stderr = process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                stdout, stderr = "", ""
            raise AssertionError(
                f"{phase} child exceeded {timeout}s\n"
                f"stdout:\n{stdout}\nstderr:\n{stderr}"
            ) from None
    finally:
        if process.poll() is None:
            process.kill()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
    assert process.returncode == 0, (
        f"{phase} child exited {process.returncode}\n"
        f"stdout:\n{stdout}\nstderr:\n{stderr}"
    )
    lines = [line for line in stdout.splitlines() if line.startswith("RESULT: ")]
    assert len(lines) == 1, (
        f"{phase} child must emit exactly one RESULT line\n"
        f"stdout:\n{stdout}\nstderr:\n{stderr}"
    )
    return json.loads(lines[0][len("RESULT: "):])


def _database_snapshot(database_url):
    store = Store(database_url)
    try:
        snapshot = {}
        with store.engine.connect() as connection:
            for table_name in (
                "workspace_identity",
                "career_profiles",
                "profile_versions",
                "career_facts",
                "companies",
                "canonical_jobs",
                "application_routes",
                "job_postings",
                "job_matches",
                "job_description_revisions",
                "applications",
                "worker_operations",
                "documents",
                "application_attempts",
                "audit_events",
            ):
                table = m.metadata.tables[table_name]
                order = list(table.primary_key.columns) or list(table.columns)
                snapshot[table_name] = [
                    dict(row)
                    for row in connection.execute(
                        select(table).order_by(*order)
                    ).mappings()
                ]
            return snapshot
    finally:
        store.engine.dispose()


def test_eligible_sustained_bounded_inbox_replays_across_process_restart_and_scan_departure(tmp_path):
    database_path = tmp_path / "sustained-bounded-inbox.sqlite"
    database_url = f"sqlite:///{database_path.as_posix()}"
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    assert not database_path.exists()

    write_result = _run_child("write", database_url, output_dir)
    assert write_result["phase"] == "write"
    assert write_result["workspace_mode"] == "FIXTURE"
    assert database_path.exists()
    write_snapshot = _database_snapshot(database_url)

    reopen_result = _run_child("reopen", database_url, output_dir)
    assert reopen_result["phase"] == "reopen"
    assert reopen_result["workspace_mode"] == "FIXTURE"
    reopen_snapshot = _database_snapshot(database_url)

    again_result = _run_child("reopen_again", database_url, output_dir)
    assert again_result["phase"] == "reopen_again"
    assert again_result["workspace_mode"] == "FIXTURE"
    again_snapshot = _database_snapshot(database_url)

    pids = {write_result["pid"], reopen_result["pid"], again_result["pid"]}
    assert len(pids) == 3
    assert all(type(pid) is int and pid > 0 for pid in pids)

    expected_cutoffs = {
        profile_id: {
            "day": DAY,
            "timezone": TIMEZONE,
            "cutoff_start": EXPECTED_CUTOFF_START,
            "cutoff_end": EXPECTED_CUTOFF_END,
        }
        for profile_id in (VISIBLE_PROFILE, DEPARTED_PROFILE, EMPTY_PROFILE)
    }
    assert reopen_result["cutoffs"] == expected_cutoffs
    assert again_result["cutoffs"] == expected_cutoffs

    assert write_result["initial"][VISIBLE_PROFILE]["contains_target"] is True
    assert write_result["initial"][VISIBLE_PROFILE]["item_count"] == 25
    assert write_result["initial"][VISIBLE_PROFILE]["has_more"] is True
    assert write_result["target_item"]["kind"] == "MATERIAL_CHANGE"
    assert write_result["target_item"]["event_at"] == "2026-12-14T16:00:00+00:00"
    assert write_result["target_item"]["source_evidence"] == [{
        "source": "Sustained Board",
        "url": "https://jobs.example.invalid/sustained-target",
        "posted_at": DAY,
    }]
    assert write_result["target_item"]["unknowns"] == ["salary not provided"]

    assert write_result["reviewed"] == write_result["reviewed_replay"]
    assert write_result["snoozed"] == write_result["snoozed_replay"]
    assert write_result["snoozed"] == write_result["departed_replay"]
    assert write_result["reviewed"]["status"] == "REVIEWED"
    assert write_result["snoozed"]["status"] == "SNOOZED"
    assert write_result["snoozed"]["snooze_until"] == SNOOZE_UNTIL
    assert reopen_result["replays"][f"{VISIBLE_PROFILE}-replay"] == write_result["reviewed"]
    assert reopen_result["replays"][f"{DEPARTED_PROFILE}-replay"] == write_result["snoozed"]
    assert again_result["replays"][f"{VISIBLE_PROFILE}-replay"] == write_result["reviewed"]
    assert again_result["replays"][f"{DEPARTED_PROFILE}-replay"] == write_result["snoozed"]
    assert reopen_result["replays"][f"{VISIBLE_PROFILE}-conflict"] == 409
    assert reopen_result["replays"][f"{DEPARTED_PROFILE}-conflict"] == 409
    assert again_result["replays"][f"{VISIBLE_PROFILE}-conflict"] == 409
    assert again_result["replays"][f"{DEPARTED_PROFILE}-conflict"] == 409
    assert reopen_result["replays"]["peer_reviewed"] == reopen_result["replays"]["peer_replay"]
    assert again_result["replays"]["peer_replay"] == reopen_result["replays"]["peer_reviewed"]
    assert reopen_result["replays"]["peer_conflict"] == 409

    assert write_result["visible_after"]["contains_target"] is False
    assert write_result["visible_after"]["item_count"] == 25
    assert write_result["visible_after"]["has_more"] is True
    assert write_result["departed_after"]["contains_target"] is False
    assert write_result["departed_after"]["item_count"] == 25
    assert write_result["departed_after"]["has_more"] is True
    assert write_result["departed_after"]["candidate_scan_truncated"] is True

    assert reopen_result["summaries"][VISIBLE_PROFILE]["contains_peer"] is True
    assert reopen_result["summaries"][VISIBLE_PROFILE]["item_count"] == 25
    assert reopen_result["summaries"][VISIBLE_PROFILE]["has_more"] is True
    assert again_result["summaries"][VISIBLE_PROFILE]["contains_peer"] is False
    assert again_result["summaries"][VISIBLE_PROFILE]["item_count"] == 25
    assert again_result["summaries"][VISIBLE_PROFILE]["has_more"] is True
    assert reopen_result["summaries"][DEPARTED_PROFILE]["candidate_scan_truncated"] is True
    assert again_result["summaries"][DEPARTED_PROFILE]["candidate_scan_truncated"] is True
    assert reopen_result["summaries"][EMPTY_PROFILE]["item_count"] == 0
    assert again_result["summaries"][EMPTY_PROFILE]["item_count"] == 0

    assert len(write_result["decision_events"]) == 2
    assert len(reopen_result["decision_events"]) == 3
    assert again_result["decision_events"] == reopen_result["decision_events"]
    assert again_snapshot == reopen_snapshot
    assert len(reopen_snapshot["audit_events"]) == len(write_snapshot["audit_events"]) + 1
    for table_name in (
        "applications", "worker_operations", "documents", "application_attempts",
    ):
        assert reopen_snapshot[table_name] == [], table_name
        assert again_snapshot[table_name] == [], table_name

    decision_rows = [
        row for row in again_snapshot["audit_events"]
        if row["action"] == "DAILY_REVIEW_DECISION"
    ]
    assert len(decision_rows) == 3
    by_id = {row["id"]: row for row in decision_rows}
    expected_decisions = {
        identity("daily-review-decision", VISIBLE_PROFILE, TARGET_JOB, REVIEW_REQUEST): (
            identity("daily-review-inbox", VISIBLE_PROFILE, TARGET_JOB),
            {"status": "REVIEWED", "snooze_until": None, "sequence": 1},
        ),
        identity("daily-review-decision", DEPARTED_PROFILE, TARGET_JOB, SNOOZE_REQUEST): (
            identity("daily-review-inbox", DEPARTED_PROFILE, TARGET_JOB),
            {"status": "SNOOZED", "snooze_until": SNOOZE_UNTIL, "sequence": 1},
        ),
        identity("daily-review-decision", VISIBLE_PROFILE, PEER_JOB, PEER_REQUEST): (
            identity("daily-review-inbox", VISIBLE_PROFILE, PEER_JOB),
            {"status": "REVIEWED", "snooze_until": None, "sequence": 1},
        ),
    }
    assert set(by_id) == set(expected_decisions)
    for event_id, (entity_id, payload) in expected_decisions.items():
        assert by_id[event_id]["entity_id"] == entity_id
        assert by_id[event_id]["payload"] == payload
    assert {row["action"] for row in again_snapshot["audit_events"]} <= {
        "PROFILE_SAVED", "MATCH_SCORED", "DAILY_REVIEW_DECISION",
    }

    for result in (write_result, reopen_result, again_result):
        assert result["workspace_mode"] == "FIXTURE"
    assert write_result["business_state_unchanged"] is True
    assert reopen_result["business_state_unchanged"] is True
    assert again_result["business_state_unchanged"] is True

    assert {path.name for path in tmp_path.iterdir()} == {
        database_path.name, output_dir.name,
    }
    assert list(output_dir.iterdir()) == []
