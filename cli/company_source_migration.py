"""Inspect and explicitly approve a validated local company-source migration."""
from __future__ import annotations

import argparse
import json
import os
import sys

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.monitoring import (
    _personal, _proposal_digest, approve_source_migration, source_version,
)


class MigrationCLIError(ValueError):
    """Stable local operator error code."""


def _read_proposal(store, proposal_id, expected_source_id):
    with store.engine.connect() as connection:
        _personal(connection)
        row = connection.execute(select(m.audit).where(
            m.audit.c.id == proposal_id,
            m.audit.c.entity_id == expected_source_id,
            m.audit.c.action == 'COMPANY_SOURCE_MIGRATION_REVIEW')).mappings().one_or_none()
        if row is None:
            raise MigrationCLIError('MIGRATION_PROPOSAL_NOT_FOUND')
        payload = dict(row['payload'])
        source = connection.execute(select(m.company_sources).where(
            m.company_sources.c.id == expected_source_id)).mappings().one_or_none()
        monitor = connection.execute(select(m.company_source_monitoring).where(
            m.company_source_monitoring.c.source_id == expected_source_id)).mappings().one_or_none()
    digest = _proposal_digest(payload)
    if (payload.get('company_source_id') != expected_source_id
            or payload.get('proposal_state') != 'PENDING'
            or payload.get('consent_ready') is not True):
        raise MigrationCLIError('MIGRATION_PROPOSAL_NOT_APPROVABLE')
    if source is None or monitor is None:
        raise MigrationCLIError('MIGRATION_SOURCE_STATE_MISSING')
    if (source_version(dict(source)) != payload.get('source_version')
            or monitor['revision'] != payload.get('monitoring_revision')
            or monitor['rediscovery_operation_id'] != payload.get('monitoring_operation_id')):
        raise MigrationCLIError('MIGRATION_SOURCE_STATE_STALE')
    return payload, digest, dict(source), dict(monitor)


def _summary(proposal_id, payload, digest, source, monitor):
    return {
        'result': 'PENDING_REVIEW',
        'proposal_id': proposal_id,
        'proposal_sha256': digest,
        'source_id': source['id'],
        'source_version': source_version(source),
        'monitoring_revision': monitor['revision'],
        'operation_id': payload['monitoring_operation_id'],
        'operation_attempt': payload['monitoring_operation_attempt'],
        'origin': payload['verified_origin'],
        'previous_strategy': payload['previous_collection_strategy'],
        'proposed_strategy': payload['proposed_collection_strategy'],
        'proposed_endpoint': payload['validated_feed_final_url'],
        'validated_feed_sha256': payload['validated_feed_sha256'],
    }


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    inspect = actions.add_parser('inspect', help='Inspect one pending source migration receipt')
    inspect.add_argument('--source-id', required=True)
    inspect.add_argument('--proposal-id', required=True)
    approve = actions.add_parser('approve', help='Review and apply one pending source migration')
    approve.add_argument('--source-id', required=True)
    approve.add_argument('--source-version', required=True)
    approve.add_argument('--proposal-id', required=True)
    approve.add_argument('--proposal-sha256', required=True)
    approve.add_argument('--monitoring-revision', type=int, required=True)
    approve.add_argument('--operation-id', required=True)
    approve.add_argument('--operation-attempt', type=int, required=True)
    approve.add_argument('--profile-id', help='Optional profile shown as operator intent only')
    approve.add_argument('--profile-version', help='Required with --profile-id; not an authority claim')
    return parser


def main(argv=None, *, input_fn=input, output=None, errors=None):
    output = output or sys.stdout
    errors = errors or sys.stderr
    args = _parser().parse_args(argv)
    if (args.action == 'approve' and bool(args.profile_id) != bool(args.profile_version)):
        print('PROFILE_INTENT_REQUIRES_ID_AND_VERSION', file=errors)
        return 2
    database_url = os.environ.get('MJOBS_DATABASE_URL')
    if not database_url:
        print('DATABASE_CONFIGURATION_REQUIRED', file=errors)
        return 2
    store = None
    try:
        store = Store(database_url)
        payload, digest, source, monitor = _read_proposal(store, args.proposal_id, args.source_id)
        summary = _summary(args.proposal_id, payload, digest, source, monitor)
        if args.action == 'inspect':
            print(json.dumps(summary, sort_keys=True), file=output)
            return 0
        expected = {
            'source_version': args.source_version,
            'proposal_sha256': args.proposal_sha256,
            'monitoring_revision': args.monitoring_revision,
            'operation_id': args.operation_id,
            'operation_attempt': args.operation_attempt,
        }
        if any(summary[key] != value for key, value in expected.items()):
            raise MigrationCLIError('MIGRATION_EXPECTED_IDENTITY_STALE')
        print(json.dumps(summary, sort_keys=True), file=output)
        if input_fn(f"Type approve {args.proposal_id} to apply this migration: ") != f'approve {args.proposal_id}':
            raise MigrationCLIError('MIGRATION_APPROVAL_NOT_CONFIRMED')
        result = approve_source_migration(store, args.proposal_id, args.proposal_sha256,
            expected_source_id=args.source_id, expected_source_version=args.source_version,
            monitoring_revision=args.monitoring_revision, operation_id=args.operation_id,
            operation_attempt=args.operation_attempt, approved=True, profile_id=args.profile_id,
            profile_version=args.profile_version)
        print(json.dumps({'result': 'APPROVED', **result}, sort_keys=True), file=output)
        return 0
    except (MigrationCLIError, ValueError) as error:
        print(str(error), file=errors)
        return 2
    except SQLAlchemyError:
        print('DATABASE_UNAVAILABLE', file=errors)
        return 2
    finally:
        if store is not None:
            store.engine.dispose()


if __name__ == '__main__':
    raise SystemExit(main())
