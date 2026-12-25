"""Inspect and explicitly disposition blocked shared AI budget holds (MJ-REF-015).

This operator tool reads or changes only the shared AI budget ledger in the
database named by MJOBS_DATABASE_URL. It never calls a provider, prints
prompts, or reveals credentials. Every mutation names the workspace, provider,
and optionally task scope plus the blocked attempt's owner token.
"""
from __future__ import annotations

import argparse
from decimal import Decimal, InvalidOperation
import json
import os
import re
import sys

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from services.ai.shared_admission import (
    MAX_BUDGET_MICROS, SharedAdmissionUnavailableError, SharedBudgetDispositionError,
)
from services.ai.shared_admission_store import (
    SQLAlchemySharedAdmissionAuthority, validate_shared_admission_database_url,
)


_COST_PATTERN = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,6})?\Z")


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("list", "settle", "acknowledge"):
        command = commands.add_parser(name)
        command.add_argument("--workspace-id", required=True)
        command.add_argument("--provider", required=True)
        command.add_argument("--task", default=None)
        if name in ("settle", "acknowledge"):
            command.add_argument("--owner-token", required=True)
        if name == "settle":
            command.add_argument(
                "--verified-cost-usd", required=True,
                help="verified provider cost in USD with at most six decimal places",
            )
    return parser


def _verified_cost_micros(raw):
    if not isinstance(raw, str) or not _COST_PATTERN.fullmatch(raw.strip()):
        raise SharedBudgetDispositionError("AI_BUDGET_DISPOSITION_INVALID")
    try:
        value = Decimal(raw.strip())
    except InvalidOperation:
        raise SharedBudgetDispositionError("AI_BUDGET_DISPOSITION_INVALID") from None
    micros = int(value * 1_000_000)
    if not 0 <= micros <= MAX_BUDGET_MICROS:
        raise SharedBudgetDispositionError("AI_BUDGET_DISPOSITION_INVALID")
    return micros


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    database_url = os.environ.get("MJOBS_DATABASE_URL")
    if not database_url:
        parser.error(
            "MJOBS_DATABASE_URL must be supplied through protected environment configuration"
        )
    engine = None
    try:
        validate_shared_admission_database_url(database_url)
        backend = make_url(database_url).get_backend_name()
        options = {"connect_args": {"timeout": 5}} if backend == "sqlite" else {}
        engine = create_engine(database_url, hide_parameters=True, **options)
        authority = SQLAlchemySharedAdmissionAuthority(engine)
        if args.command == "list":
            result = authority.list_blocked_budget_holds(
                workspace_id=args.workspace_id, provider=args.provider, task=args.task)
        elif args.command == "settle":
            result = authority.dispose_blocked_budget_hold(
                workspace_id=args.workspace_id, provider=args.provider, task=args.task,
                owner_token=args.owner_token, action="settle_verified_cost",
                verified_cost_micros=_verified_cost_micros(args.verified_cost_usd),
            )
        else:
            result = authority.dispose_blocked_budget_hold(
                workspace_id=args.workspace_id, provider=args.provider, task=args.task,
                owner_token=args.owner_token, action="acknowledge_over_liability",
            )
        print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))
        return 0
    except SharedBudgetDispositionError as error:
        print(json.dumps({"code": error.code}), file=sys.stderr)
        return 1
    except SharedAdmissionUnavailableError as error:
        print(json.dumps({"code": str(error)}), file=sys.stderr)
        return 1
    except ValueError:
        print('{"code": "AI_BUDGET_DISPOSITION_INVALID"}', file=sys.stderr)
        return 1
    except SQLAlchemyError:
        print('{"code": "AI_BUDGET_LEDGER_UNAVAILABLE"}', file=sys.stderr)
        return 1
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
