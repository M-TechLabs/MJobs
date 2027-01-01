"""Inspect and explicitly approve a validated ATS source migration.

This is the disjoint issue-78 operator CLI. It performs no network fetches and
only reads or applies durable synthetic/local receipts already recorded by the
issue-owned ATS migration module.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.ats_migration import (
    APPROVED_ACTION,
    approve_ats_migration,
    list_pending_ats_migration_proposals,
    read_ats_migration_proposal,
)


class AtsMigrationCLIError(ValueError):
    """Stable local operator error code."""


def _summary(proposal_id, receipt):
    payload = receipt["payload"]
    board = payload["validated_board"]
    return {
        "result": "PENDING_REVIEW",
        "migration_kind": "ATS_BOARD",
        "proposal_id": proposal_id,
        "proposal_sha256": receipt["proposal_digest"],
        "source_id": receipt["source"]["id"],
        "source_version": payload["source_version"],
        "monitoring_revision": payload.get("monitoring_revision"),
        "operation_id": payload["monitoring_operation_id"],
        "operation_attempt": payload["monitoring_operation_attempt"],
        "origin": payload.get("verified_origin"),
        "previous_strategy": payload["previous_collection_strategy"],
        "proposed_strategy": payload["proposed_collection_strategy"],
        "previous_provider": payload["previous_provider"],
        "proposed_provider": payload["provider"],
        "proposed_tenant": payload["tenant"],
        "proposed_endpoint": payload["endpoint"],
        "inventory_sha256": board["inventory_sha256"],
        "jobs_enumerated": board["jobs_enumerated"],
        "validation_evidence": list(board.get("validation_evidence") or ()),
    }


def _already_applied(store, proposal_id, source_id):
    with store.engine.connect() as connection:
        return connection.execute(
            select(m.audit.c.id)
            .where(
                m.audit.c.entity_id == source_id,
                m.audit.c.action == APPROVED_ACTION,
                m.audit.c.payload["proposal_id"].as_string() == proposal_id,
            )
            .limit(1)
        ).first() is not None


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    listing = actions.add_parser("list", help="List current eligible ATS proposals")
    listing.add_argument("--limit", type=int, default=25)
    inspect = actions.add_parser("inspect", help="Inspect one pending ATS proposal")
    inspect.add_argument("--source-id", required=True)
    inspect.add_argument("--proposal-id", required=True)
    approve = actions.add_parser("approve", help="Review and apply one pending ATS proposal")
    approve.add_argument("--source-id", required=True)
    approve.add_argument("--source-version", required=True)
    approve.add_argument("--proposal-id", required=True)
    approve.add_argument("--proposal-sha256", required=True)
    approve.add_argument("--operation-id", required=True)
    approve.add_argument("--operation-attempt", type=int, required=True)
    approve.add_argument("--monitoring-revision", type=int)
    approve.add_argument("--profile-id")
    approve.add_argument("--profile-version")
    return parser


def main(argv=None, *, input_fn=input, output=None, errors=None):
    output = output or sys.stdout
    errors = errors or sys.stderr
    args = _parser().parse_args(argv)
    if (args.action == "approve" and bool(args.profile_id) != bool(args.profile_version)):
        print("PROFILE_INTENT_REQUIRES_ID_AND_VERSION", file=errors)
        return 2
    if args.action == "approve" and args.monitoring_revision == 0:
        args.monitoring_revision = None
    if (
        args.action == "approve"
        and args.monitoring_revision is not None
        and args.monitoring_revision < 1
    ):
        print("ATS_MIGRATION_REVISION_INVALID", file=errors)
        return 2
    database_url = os.environ.get("MJOBS_DATABASE_URL")
    if not database_url:
        print("DATABASE_CONFIGURATION_REQUIRED", file=errors)
        return 2
    store = None
    try:
        store = Store(database_url)
        if args.action == "list":
            if not 1 <= args.limit <= 100:
                raise AtsMigrationCLIError("ATS_MIGRATION_LIST_LIMIT_INVALID")
            print(
                json.dumps(
                    {
                        "proposals": list_pending_ats_migration_proposals(
                            store, args.limit
                        )
                    },
                    sort_keys=True,
                ),
                file=output,
            )
            return 0
        receipt = read_ats_migration_proposal(
            store, args.proposal_id, args.source_id
        )
        summary = _summary(args.proposal_id, receipt)
        if args.action == "inspect":
            print(json.dumps(summary, sort_keys=True), file=output)
            return 0
        expected = {
            "source_version": args.source_version,
            "proposal_sha256": args.proposal_sha256,
            "monitoring_revision": args.monitoring_revision,
            "operation_id": args.operation_id,
            "operation_attempt": args.operation_attempt,
        }
        if any(summary[key] != value for key, value in expected.items()):
            raise AtsMigrationCLIError("ATS_MIGRATION_EXPECTED_IDENTITY_STALE")
        if _already_applied(store, args.proposal_id, args.source_id):
            raise AtsMigrationCLIError("ATS_MIGRATION_ALREADY_APPLIED")
        print(json.dumps(summary, sort_keys=True), file=output)
        if input_fn(
            f"Type approve {args.proposal_id} to apply this ATS migration: "
        ) != f"approve {args.proposal_id}":
            raise AtsMigrationCLIError("ATS_MIGRATION_APPROVAL_NOT_CONFIRMED")
        result = approve_ats_migration(
            store,
            args.proposal_id,
            args.proposal_sha256,
            expected_source_id=args.source_id,
            expected_source_version=args.source_version,
            operation_id=args.operation_id,
            operation_attempt=args.operation_attempt,
            approved=True,
            monitoring_revision=args.monitoring_revision,
            profile_id=args.profile_id,
            profile_version=args.profile_version,
        )
        print(json.dumps({"result": "APPROVED", **result}, sort_keys=True), file=output)
        return 0
    except (AtsMigrationCLIError, ValueError) as error:
        print(str(error), file=errors)
        return 2
    except SQLAlchemyError:
        print("DATABASE_UNAVAILABLE", file=errors)
        return 2
    finally:
        if store is not None:
            store.engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
