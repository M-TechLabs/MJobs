"""Inspect and explicitly approve a validated local company-source migration."""
from __future__ import annotations

import argparse
import json
import os
import sys

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.company_discovery.monitoring import (
    _json_migration_transition_allowed,
    _authority, _monitor_origin, _personal, _proposal_digest, _snapshot, approve_source_migration,
    source_version,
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


def _eligible_pending_proposals(store, limit):
    """Return a bounded current-only review queue without fetching source URLs."""
    with store.engine.connect() as connection:
        _personal(connection)
        receipts = list(connection.execute(select(m.audit).where(
            m.audit.c.action == 'COMPANY_SOURCE_MIGRATION_REVIEW'
        ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id).limit(500)).mappings())
        eligible = []
        for receipt in receipts:
            payload = receipt['payload']
            source_id = payload.get('company_source_id') if isinstance(payload, dict) else None
            if (not isinstance(source_id, str) or receipt['entity_id'] != source_id
                    or payload.get('proposal_state') != 'PENDING'
                    or payload.get('proposal_version') != 1
                    or payload.get('consent_ready') is not True):
                continue
            source = connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == source_id)).mappings().one_or_none()
            monitor = connection.execute(select(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == source_id)).mappings().one_or_none()
            if source is None or monitor is None:
                continue
            source = dict(source)
            monitor = dict(monitor)
            operation_id = payload.get('monitoring_operation_id')
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one_or_none()
            if (operation is None or not isinstance(operation['params'], dict)
                    or operation['state'] != 'BLOCKED'
                    or operation['error'] != 'COMPANY_SOURCE_MIGRATION_REVIEW_REQUIRED'
                    or operation['kind'] != 'COMPANY_DISCOVER'
                    or operation['entity_id'] != source['company_id']
                    or operation['attempt_count'] != payload.get('monitoring_operation_attempt')
                    or operation['params'].get('monitoring_source_id') != source_id
                    or operation['params'].get('monitoring_revision') != payload.get('monitoring_revision')
                    or source_version(source) != payload.get('source_version')
                    or not source['enabled'] or not monitor['enabled']
                    or monitor['source_snapshot'] != _snapshot(source)
                    or monitor['revision'] != payload.get('monitoring_revision')
                    or monitor['rediscovery_operation_id'] != operation_id
                    or not _json_migration_transition_allowed(
                        source['provider'], source['collection_strategy'],
                        payload.get('provider'), payload.get('proposed_collection_strategy'))
                    or payload.get('previous_provider') != source['provider']
                    or payload.get('previous_collection_strategy') != source['collection_strategy']
                    or payload.get('previous_company_id') != source['company_id']
                    or payload.get('previous_tenant') != source['tenant']
                    or payload.get('previous_endpoint') != source['endpoint']
                    or payload.get('previous_career_url') != source['career_url']
                    or payload.get('careers_url') != source['career_url']
                    or source['tenant'] != source['company_id']
                    or payload.get('proposed_company_id') != source['company_id']
                    or payload.get('tenant') != source['tenant']
                    or payload.get('provider') != 'json_feed'
                    or payload.get('proposed_collection_strategy') != 'PUBLIC_JSON'
                    or payload.get('verified_company_id') != source['company_id']
                    or payload.get('verified_tenant') != source['tenant']
                    or payload.get('verified_domain_match') is not True
                    or payload.get('identity_authorization') != 'VERIFIED_DOMAIN_MATCH'
                    or payload.get('resolution_evidence') != ['VERIFIED_DOMAIN_MATCH']
                    or _monitor_origin(payload.get('verified_origin')) != _monitor_origin(source['career_url'])
                    or _monitor_origin(payload.get('validated_feed_final_url')) != _monitor_origin(source['career_url'])
                    or payload.get('validated_feed_content_type') not in
                        ('application/feed+json', 'application/json')
                    or not isinstance(payload.get('validated_feed_sha256'), str)
                    or len(payload['validated_feed_sha256']) != 64
                    or any(character not in '0123456789abcdef'
                           for character in payload['validated_feed_sha256'].casefold())):
                continue
            try:
                proof = _authority(connection, source, monitor['authorization'], monitor['domain_evidence'])
            except ValueError:
                continue
            if not proof:
                continue
            replacement_id = identity(payload['proposed_company_id'], payload['provider'],
                                       payload['tenant'], payload['careers_url'])
            replacement_conflict = connection.execute(select(m.company_sources.c.id).where(
                (m.company_sources.c.id == replacement_id) | (
                    (m.company_sources.c.company_id == payload['proposed_company_id'])
                    & (m.company_sources.c.provider == payload['provider'])
                    & (m.company_sources.c.tenant == payload['tenant'])
                    & (m.company_sources.c.career_url == payload['careers_url'])
                )).limit(1)).first()
            if replacement_conflict:
                continue
            already_applied = connection.execute(select(m.audit.c.id).where(
                m.audit.c.action == 'COMPANY_SOURCE_MIGRATION_APPROVED',
                m.audit.c.payload['proposal_id'].as_string() == receipt['id'])).first()
            if already_applied:
                continue
            digest = _proposal_digest(payload)
            eligible.append(_summary(receipt['id'], payload, digest, source, monitor))
            if len(eligible) >= limit:
                break
    return eligible


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    listing = actions.add_parser('list', help='List current eligible pending migrations')
    listing.add_argument('--limit', type=int, default=25)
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
        if args.action == 'list':
            if not 1 <= args.limit <= 100:
                raise MigrationCLIError('MIGRATION_LIST_LIMIT_INVALID')
            print(json.dumps({'proposals': _eligible_pending_proposals(store, args.limit)},
                             sort_keys=True), file=output)
            return 0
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
