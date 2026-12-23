"""Stable test-file sharding; a failed or empty shard cannot report success."""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import shutil
import uuid
from pathlib import Path
from statistics import median
from urllib.parse import urlsplit, urlunsplit
import xml.etree.ElementTree as ET

from tools.ci.integration_split import (
    SPLIT_NODES,
    SPLIT_ONLY_FILES,
    invocation,
    target_weights,
)
from tools.ci.integration_timing_profile import report_timings
from tools.ci.junit_identity import load_hosted_skips
from tools.ci.shard_evidence import PROOF_NAME, TEMPLATE_TARGET, verify_shard

ROOT = Path(__file__).resolve().parents[2]


def weighted_groups(files: list[str], count: int, timings: dict[str, float],
                    *, parallel_nodes: frozenset[str] = frozenset()) -> list[list[str]]:
    """Longest-processing-time scheduling with deterministic, nonempty groups.

    ``parallel_nodes`` are tests that run in their own parallel process beside
    the regular group in the same shard. They do not add serially to a shard's
    wall time, so they are distributed evenly over shards whose regular load
    already hides their wait, and ballast groups that would otherwise be empty.
    """
    known = {path: value for path in files
             if isinstance(value := timings.get(path), (int, float))
             and math.isfinite(value) and value > 0}
    fallback = median(known.values()) if known else 1.0

    def weight(path: str) -> float:
        return known.get(path, fallback)

    groups: list[list[str]] = [[] for _ in range(count)]
    totals = [0.0] * count
    regular = [path for path in files if path not in parallel_nodes]
    parallel = [path for path in files if path in parallel_nodes]
    for path in sorted(regular, key=lambda path: (-weight(path), path)):
        index = min(range(count), key=lambda i: (totals[i], len(groups[i]), i))
        groups[index].append(path)
        totals[index] += weight(path)
    clock_counts = [0] * count
    clock_max = [0.0] * count
    for path in sorted(parallel, key=lambda path: (-weight(path), path)):
        current = weight(path)
        index = min(range(count), key=lambda i: (
            clock_counts[i],
            max(totals[i], max(clock_max[i], current)) - max(totals[i], clock_max[i]),
            max(totals[i], max(clock_max[i], current)),
            max(clock_max[i], current), totals[i], len(groups[i]), i,
        ))
        groups[index].append(path)
        clock_counts[index] += 1
        clock_max[index] = max(clock_max[index], current)
    return [sorted(group) for group in groups]


def select_files(root: Path, suite: str, index: int, count: int) -> list[str]:
    if suite not in {'browser', 'integration'} or count < 1 or not 0 <= index < count:
        raise ValueError('Invalid test shard')
    folder = root / 'tests' / suite
    files = sorted(set(folder.rglob('test_*.py')) | set(folder.rglob('*_test.py')))
    paths = [path.relative_to(root).as_posix() for path in files]
    profile = root / f'tools/ci/{suite}_timings.json'
    if profile.is_file():
        data = json.loads(profile.read_text(encoding='utf-8'))
        targets, timings = paths, data['seconds']
        parallel_nodes: frozenset[str] = frozenset()
        if suite == 'integration':
            targets, timings = target_weights(paths, timings, data.get('case_seconds', {}))
            parallel_nodes = frozenset(node for node in SPLIT_NODES if node in targets)
        selected = weighted_groups(targets, count, timings, parallel_nodes=parallel_nodes)[index]
    else:
        selected = [path for n, path in enumerate(paths) if n % count == index]
    if suite == 'integration':
        # Exercise real socket timing contracts before unrelated tests in the
        # same shard. Stable ordering must not change weighted assignments,
        # split-node ownership, or the exact test inventory.
        priority = {
            'tests/integration/test_source_http_socket_budget.py': 0,
            'tests/integration/test_source_adapter_connect_cancellation.py': 1,
        }
        selected.sort(key=lambda path: priority.get(path, len(priority)))
    return selected


def _redis_keys(env: dict[str, str]) -> list[str]:
    return sorted(
        key for key, value in env.items()
        if 'REDIS' in key and key.endswith('_URL') and isinstance(value, str)
        and value.startswith(('redis://', 'rediss://'))
    )


def _postgres_keys(env: dict[str, str]) -> list[str]:
    return sorted(
        key for key, value in env.items()
        if (key.endswith('_POSTGRES_URL') or key == 'MJOBS_DATABASE_URL')
        and isinstance(value, str) and value.startswith(('postgresql://', 'postgresql+'))
    )


def _redis_database(url: str) -> int:
    parsed = urlsplit(url)
    value = parsed.path.lstrip('/')
    if value == '':
        return 0
    if not value.isdigit():
        raise ValueError('Redis URL database must be numeric')
    database = int(value)
    if not 0 <= database <= 15:
        raise ValueError('Redis URL database must be between 0 and 15')
    return database


def _with_redis_database(url: str, database: int) -> str:
    parsed = urlsplit(url)
    return urlunsplit((parsed.scheme, parsed.netloc, f'/{database}', parsed.query, parsed.fragment))


def _postgres_database(url: str) -> str:
    parsed = urlsplit(url)
    name = parsed.path.lstrip('/')
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', name):
        raise ValueError('PostgreSQL URL database name is invalid')
    return name


def _with_postgres_database(url: str, database: str) -> str:
    parsed = urlsplit(url)
    return urlunsplit((parsed.scheme, parsed.netloc, f'/{database}', parsed.query, parsed.fragment))


def _derived_database(original: str, shard_index: int, group_index: int, token: str) -> str:
    suffix = f'_p{shard_index}g{group_index}_{token}'
    base = re.sub(r'[^a-z0-9_]', '_', original.lower())
    if not re.fullmatch(r'[a-z_][a-z0-9_]*', base):
        base = 'mjobs_test_' + base
    name = (base[:63 - len(suffix)] + suffix).lower()
    if len(name) > 63 or not re.fullmatch(r'[a-z_][a-z0-9_]{0,62}', name):
        raise ValueError('Derived PostgreSQL database name is invalid')
    return name


def isolate_clock_group_environments(
    base_env: dict[str, str], *, shard_index: int, clock_targets: list[str],
    token: str,
) -> tuple[list[dict[str, object]], str, list[str]]:
    """Give every parallel clock group its own Redis DB number and PostgreSQL DBs.

    The regular group keeps the shard's base environment unchanged. Each clock
    group receives a Redis database number unused by the base environment and
    by every sibling group, plus fresh PostgreSQL database names derived from
    each configured base database and created before the groups start.
    """
    redis_keys = _redis_keys(base_env)
    base_redis = {_redis_database(base_env[key]) for key in redis_keys}
    available = [number for number in range(1, 16) if number not in base_redis]
    if len(clock_targets) > len(available):
        raise ValueError('Not enough isolated Redis database numbers for parallel groups')
    postgres_keys = _postgres_keys(base_env)
    if not postgres_keys:
        raise ValueError('Parallel integration groups require configured PostgreSQL URLs')
    admin_key = 'MJOBS_TEST_POSTGRES_URL' if 'MJOBS_TEST_POSTGRES_URL' in postgres_keys else postgres_keys[0]
    admin_url = base_env[admin_key]
    group_specs: list[dict[str, object]] = []
    all_databases: list[str] = []
    for slot, target in enumerate(clock_targets, start=1):
        database_number = available[slot - 1]
        env = dict(base_env)
        for key in redis_keys:
            env[key] = _with_redis_database(base_env[key], database_number)
        databases: list[str] = []
        for key in postgres_keys:
            original = _postgres_database(base_env[key])
            derived = _derived_database(original, shard_index, slot, token)
            env[key] = _with_postgres_database(base_env[key], derived)
            if derived not in databases:
                databases.append(derived)
        all_databases.extend(name for name in databases if name not in all_databases)
        group_specs.append({
            'name': f'clock-{slot}',
            'target': target,
            'env': env,
            'redis_database': database_number,
            'databases': databases,
        })
    return group_specs, admin_url, all_databases


def create_group_databases(admin_url: str, databases: list[str]) -> None:
    from sqlalchemy import create_engine

    for name in databases:
        if len(name) > 63 or not re.fullmatch(r'[a-z_][a-z0-9_]{0,62}', name):
            raise ValueError('Refusing to create an invalid disposable database name')
    engine = create_engine(
        admin_url, isolation_level='AUTOCOMMIT',
        connect_args={'connect_timeout': 5}, hide_parameters=True,
    )
    created: list[str] = []
    try:
        with engine.connect() as connection:
            for name in databases:
                connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
                created.append(name)
    except BaseException:
        try:
            with engine.connect() as connection:
                for name in reversed(created):
                    connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        except Exception:
            pass
        raise
    finally:
        engine.dispose()


def drop_group_databases(admin_url: str, databases: list[str]) -> None:
    from sqlalchemy import create_engine

    if not databases:
        return
    try:
        engine = create_engine(
            admin_url, isolation_level='AUTOCOMMIT',
            connect_args={'connect_timeout': 5}, hide_parameters=True,
        )
        try:
            with engine.connect() as connection:
                for name in reversed(databases):
                    if len(name) > 63 or not re.fullmatch(r'[a-z_][a-z0-9_]{0,62}', name):
                        continue
                    connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        finally:
            engine.dispose()
    except Exception as error:
        print(f'Warning: could not drop disposable group databases: {type(error).__name__}', flush=True)


def _group_plan(selected: list[str]) -> list[dict[str, object]]:
    regular = [target for target in selected if target not in SPLIT_NODES]
    clock = [target for target in selected if target in SPLIT_NODES]
    groups: list[dict[str, object]] = []
    if regular:
        regular_files = set(regular)
        excluded = [
            node for node in SPLIT_NODES
            if node.split('::', 1)[0] in regular_files
        ]
        groups.append({
            'name': 'regular', 'targets': regular, 'paths': regular, 'excluded': excluded,
            'isolated': False,
        })
    for slot, target in enumerate(clock, start=1):
        groups.append({
            'name': f'clock-{slot}', 'target': target, 'targets': [target], 'paths': [target],
            'excluded': [],
            'isolated': True, 'clock_index': slot - 1,
        })
    return groups


def _pytest_command(paths: list[str], report: Path, *, suite: str) -> list[str]:
    command = [sys.executable, '-m', 'pytest', '-q', *paths, '--junitxml', str(report)]
    command.extend(['-p', 'tools.ci.shard_collection'])
    if suite == 'integration':
        command.extend(['-p', 'tools.ci.shard_selection', '--durations=20', '--durations-min=0.5'])
    return command


def _merge_junit(report_paths: list[Path], destination: Path) -> None:
    root = ET.Element('testsuites', {'name': 'pytest tests'})
    cases = []
    for report_path in report_paths:
        if not report_path.is_file():
            continue
        for case in ET.parse(report_path).getroot().iter('testcase'):
            cases.append(case)
    identities = set()
    for case in cases:
        identity = (case.get('classname'), case.get('name'))
        if not all(identity) or identity in identities:
            raise ValueError('Duplicate or missing JUnit identity across parallel groups')
        identities.add(identity)
    failures = sum(case.find('failure') is not None for case in cases)
    errors = sum(case.find('error') is not None for case in cases)
    skipped = sum(case.find('skipped') is not None for case in cases)
    total_time = sum(float(case.get('time', '0') or 0) for case in cases)
    suite = ET.SubElement(root, 'testsuite', {
        'name': 'pytest',
        'tests': str(len(cases)),
        'failures': str(failures),
        'errors': str(errors),
        'skipped': str(skipped),
        'time': f'{total_time:.3f}',
    })
    for case in cases:
        suite.append(case)
    destination.parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(root).write(destination, encoding='utf-8', xml_declaration=True)


def _merge_manifests(group_manifests: list[tuple[dict[str, object], dict]], selected: list[str]) -> dict:
    inventory: set[str] = set()
    selected_rows: list[dict[str, str]] = []
    completed: list[str] = []
    seen_nodeids: set[str] = set()
    seen_identities: set[tuple[str, str]] = set()
    for group, manifest in group_manifests:
        for field in ('inventory', 'excluded', 'selected', 'completed'):
            if not isinstance(manifest.get(field), list):
                raise ValueError(f'Group evidence is missing {field}')
        group_inventory = manifest['inventory']
        group_excluded = manifest['excluded']
        group_selected = [row['nodeid'] for row in manifest['selected']]
        group_completed = manifest['completed']
        if (len(set(group_inventory)) != len(group_inventory)
                or len(set(group_excluded)) != len(group_excluded)
                or set(group_excluded) != set(group.get('excluded', []))
                or not set(group_excluded) <= set(group_inventory)
                or len(set(group_selected)) != len(group_selected)
                or not set(group_selected) <= set(group_inventory)
                or len(set(group_completed)) != len(group_completed)
                or sorted(group_completed) != sorted(group_selected)
                or set(group_selected) & set(group_excluded)
                or sorted(group_selected) != sorted(set(group_inventory) - set(group_excluded))):
            raise ValueError(f'Group {group["name"]} collection or completion mismatch')
        inventory.update(group_inventory)
        for row in manifest['selected']:
            nodeid = row['nodeid']
            identity = (row['classname'], row['name'])
            if nodeid in seen_nodeids or identity in seen_identities:
                raise ValueError('Duplicate test across parallel groups')
            seen_nodeids.add(nodeid)
            seen_identities.add(identity)
            selected_rows.append(row)
        for nodeid in group_completed:
            if nodeid in completed:
                raise ValueError('Duplicate completed test across parallel groups')
        completed.extend(group_completed)
    canonical = {
        'inventory': sorted(inventory),
        'excluded': sorted(invocation(selected)[1]),
        'selected': sorted(selected_rows, key=lambda row: row['nodeid']),
        'completed': sorted(completed),
    }
    return canonical


def _allowed_missing_targets(manifest: dict, missing: set[str]) -> set[str]:
    allowed: set[str] = set()
    excluded = set(manifest.get('excluded', []))
    inventory = manifest.get('inventory', [])
    scheduled = {
        row['nodeid'] for row in manifest.get('selected', [])
        if row.get('nodeid') in SPLIT_NODES
    }
    for target in missing:
        if target in SPLIT_NODES or target not in SPLIT_ONLY_FILES:
            continue
        nodes = {node for node in inventory if node.split('::', 1)[0] == target}
        if nodes and nodes <= excluded | scheduled:
            allowed.add(target)
    return allowed


def run_integration_groups(
    selected: list[str], *, report: Path, manifest_path: Path, root: Path = ROOT,
    index: int = 0, count: int | None = None, hosted: bool = False,
    postgres_template: bool = False,
) -> int:
    """Run regular targets beside each clock target in isolated parallel groups."""
    plan = _group_plan(selected)
    clock_plan = [group for group in plan if group['isolated']]
    clock_targets = [group['target'] for group in clock_plan]
    base_env = os.environ.copy()
    token = uuid.uuid4().hex[:8]
    report.unlink(missing_ok=True)
    manifest_path.unlink(missing_ok=True)
    clock_envs, admin_url, databases = isolate_clock_group_environments(
        base_env, shard_index=index, clock_targets=clock_targets, token=token,
    )
    for group, env_spec in zip(clock_plan, clock_envs, strict=True):
        group['env'] = env_spec['env']
        group['redis_database'] = env_spec['redis_database']
        group['databases'] = env_spec['databases']
    for group in plan:
        if not group['isolated']:
            group['env'] = base_env
    scratch = Path(tempfile.mkdtemp(prefix='mjobs-integration-groups-'))
    processes: list[tuple[dict[str, object], subprocess.Popen, Path, Path]] = []
    try:
        create_group_databases(admin_url, databases)
        for slot, group in enumerate(plan):
            group_report = scratch / f'group-{slot}.xml'
            group_manifest = scratch / f'group-{slot}-collection.json'
            env = dict(group['env'])
            env['MJOBS_CI_SHARD_COLLECTION_PATH'] = str(group_manifest)
            env['MJOBS_CI_EXCLUDE_NODES'] = json.dumps(group['excluded'])
            command = _pytest_command(group['paths'], group_report, suite='integration')
            process = subprocess.Popen(command, cwd=root, env=env)
            processes.append((group, process, group_report, group_manifest))
        results = []
        for group, process, group_report, group_manifest in processes:
            results.append((group, process.wait(), group_report, group_manifest))
        first_failure = next((code for _group, code, _r, _m in results if code != 0), 0)
        if first_failure != 0:
            try:
                _merge_junit([group_report for _g, _c, group_report, _m in results], report)
            except Exception as error:
                print(f'Warning: could not merge failed parallel reports: {type(error).__name__}',
                      flush=True)
            return first_failure
        manifests: list[tuple[dict[str, object], dict]] = []
        for group, _code, group_report, group_manifest in results:
            if not group_manifest.is_file() or not group_report.is_file():
                raise ValueError(f'Missing group evidence for {group["name"]}')
            manifests.append((group, json.loads(group_manifest.read_text(encoding='utf-8'))))
        canonical = _merge_manifests(manifests, selected)
        _merge_junit([group_report for _g, _c, group_report, _m in results], report)
        verify_shard(
            canonical, report, selected, split=True, postgres_template=postgres_template,
            allowed_skips=load_hosted_skips(root, 'integration') if hosted else None,
        )
        canonical.update(suite='integration', index=index, count=count if count is not None else 1,
                         targets=selected)
        manifest_path.write_text(json.dumps(canonical) + '\n', encoding='utf-8')
        observed = report_timings(report, selected, split=True)
        missing = set(selected) - observed.keys()
        allowed = _allowed_missing_targets(canonical, missing)
        if missing - allowed:
            raise ValueError(
                f'Missing integration reports for: {sorted(missing - allowed)}')
        print(f'Verified execution reports for all {len(selected)} assigned targets', flush=True)
        return 0
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        drop_group_databases(admin_url, databases)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--suite', choices=['browser', 'integration'], required=True)
    parser.add_argument('--index', type=int, required=True)
    parser.add_argument('--count', type=int, required=True)
    parser.add_argument('--list', action='store_true')
    parser.add_argument('--hosted', action='store_true', help='Enforce reviewed hosted skip contract')
    args = parser.parse_args()
    selected = select_files(ROOT, args.suite, args.index, args.count)
    if not selected:
        raise ValueError('Empty test shard must not pass')
    print(f'{args.suite} shard {args.index + 1}/{args.count}: {len(selected)} targets', flush=True)
    if args.list:
        print('\n'.join(selected))
        return 0
    output = ROOT / 'outputs/ci'
    output.mkdir(parents=True, exist_ok=True)
    report = output / f'{args.suite}-{args.index}.xml'
    report.unlink(missing_ok=True)
    manifest_path = output / f'{args.suite}-{args.index}-collection.json'
    manifest_path.unlink(missing_ok=True)
    split = args.suite == 'integration' and (ROOT / 'tools/ci/integration_timings.json').is_file()
    paths, excluded = invocation(selected) if split else (selected, [])
    env = os.environ.copy()
    postgres_template = (args.suite == 'integration'
                         and env.get('MJOBS_CI_POSTGRES_TEMPLATE') == '1')
    if TEMPLATE_TARGET in selected:
        (output / PROOF_NAME).unlink(missing_ok=True)
        if postgres_template:
            from fixtures.postgres_ci_template import require_template_inputs
            require_template_inputs(env)
    if args.suite == 'integration' and split and any(target in SPLIT_NODES for target in selected):
        return run_integration_groups(
            selected, report=report, manifest_path=manifest_path, root=ROOT,
            index=args.index, count=args.count, hosted=args.hosted,
            postgres_template=postgres_template,
        )
    env['MJOBS_CI_SHARD_COLLECTION_PATH'] = str(manifest_path)
    env['MJOBS_CI_EXCLUDE_NODES'] = json.dumps(excluded)
    command = _pytest_command(paths, report, suite=args.suite)
    if args.suite == 'browser':
        command.extend(['--durations=20', '--durations-min=0.5'])
    result = subprocess.run(command, cwd=ROOT, env=env, check=False).returncode
    if result == 0:
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        verify_shard(manifest, report, selected, split=split,
                     postgres_template=postgres_template,
                     allowed_skips=load_hosted_skips(ROOT, args.suite) if args.hosted else None)
        manifest.update(suite=args.suite, index=args.index, count=args.count, targets=selected)
        manifest_path.write_text(json.dumps(manifest) + '\n', encoding='utf-8')
        observed = report_timings(report, selected, split=split)
        missing = set(selected) - observed.keys()
        allowed = _allowed_missing_targets(manifest, missing)
        if missing - allowed:
            raise ValueError(
                f'Missing integration reports for: {sorted(missing - allowed)}')
        print(f'Verified execution reports for all {len(selected)} assigned targets', flush=True)
    return result


if __name__ == '__main__':
    raise SystemExit(main())
