"""Refresh committed integration scheduling weights from a complete successful run."""
from __future__ import annotations

import argparse
import json
import math
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from tools.ci.integration_split import SPLIT_NODES, target_file, target_for_case

ROOT = Path(__file__).resolve().parents[2]


def integration_files(root: Path) -> list[str]:
    folder = root / 'tests/integration'
    return sorted(p.relative_to(root).as_posix() for p in
                  set(folder.rglob('test_*.py')) | set(folder.rglob('*_test.py')))


def report_timings(report: Path, files: list[str], *, split: bool = False) -> dict[str, float]:
    modules = {'.'.join(Path(p).with_suffix('').parts): p for p in map(target_file, files)}
    weights: dict[str, float] = {}
    identities = set()
    for case in ET.parse(report).iter('testcase'):
        identity = (case.get('classname', ''), case.get('name', ''))
        if not all(identity) or identity in identities:
            raise ValueError(f'Duplicate or missing test identity in {report.name}')
        identities.add(identity)
        module = case.get('classname', '')
        while module and module not in modules:
            module = module.rpartition('.')[0]
        if not module:
            raise ValueError(f'Unmapped testcase in {report.name}: {case.get("classname")}')
        if case.find('failure') is not None or case.find('error') is not None:
            raise ValueError(f'Failed testcase in {report.name}')
        seconds = float(case.get('time', 'nan'))
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError(f'Invalid testcase duration in {report.name}')
        path = modules[module]
        if split:
            path = target_for_case(path, case.get('classname', ''), case.get('name', ''))
        weights[path] = weights.get(path, 0.0) + seconds
    if not weights:
        raise ValueError(f'Empty test report: {report.name}')
    return weights


def complete_target_profile(files: list[str], reports: list[Path]) -> dict[str, float]:
    weights: dict[str, float] = {}
    for report in reports:
        current = report_timings(report, files, split=True)
        if weights.keys() & current.keys():
            raise ValueError('A test file appeared in multiple shard reports')
        weights.update(current)
    expected = set(files) | {node for node in SPLIT_NODES if target_file(node) in files}
    # A file whose every test is a split clock node has no whole-file remainder
    # weight; its split-node weights cover the file completely.
    covered_by_split = {
        target_file(node) for node in SPLIT_NODES
        if target_file(node) in files and node in weights
    }
    missing = expected - weights.keys() - covered_by_split
    if missing:
        raise ValueError(f'Missing test files: {sorted(missing)}')
    if not weights:
        raise ValueError('No test timing data')
    return {p: round(seconds, 3) for p, seconds in sorted(weights.items())}


def complete_profile(files: list[str], reports: list[Path]) -> dict[str, float]:
    weights = complete_target_profile(files, reports)
    for node in SPLIT_NODES:
        if node in weights:
            parent = target_file(node)
            weights[parent] = weights.get(parent, 0.0) + weights.pop(node)
    return {p: round(seconds, 3) for p, seconds in sorted(weights.items())}


def blend_timings(
    latest: dict[str, float], previous: dict[str, float], latest_weight: float = 2 / 3,
) -> dict[str, float]:
    """Smooth runner-to-runner variance without carrying removed files forward."""
    if not math.isfinite(latest_weight) or not 0 < latest_weight <= 1:
        raise ValueError('Latest weight must be in (0, 1]')
    result = {}
    for path, seconds in sorted(latest.items()):
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError(f'Invalid latest timing: {path}')
        historical = previous.get(path)
        if (isinstance(historical, (int, float)) and not isinstance(historical, bool)
                and math.isfinite(historical) and historical >= 0):
            seconds = latest_weight * seconds + (1 - latest_weight) * historical
        result[path] = round(seconds, 3)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=int, required=True)
    parser.add_argument('--head', required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--previous', type=Path,
                        help='Blend a prior successful profile with the latest run')
    parser.add_argument('--latest-weight', type=float, default=2 / 3)
    parser.add_argument('reports', type=Path, nargs='+')
    args = parser.parse_args()
    if args.run <= 0 or not re.fullmatch(r'[0-9a-f]{40}', args.head):
        parser.error('Expected a positive run ID and full lowercase commit SHA')
    files = integration_files(ROOT)
    targets = complete_target_profile(files, args.reports)
    case_seconds = {node: targets.pop(node) for node in SPLIT_NODES if node in targets}
    for node, seconds in case_seconds.items():
        parent = target_file(node)
        targets[parent] = targets.get(parent, 0.0) + seconds
    weights = {path: round(seconds, 3) for path, seconds in targets.items()}
    profile = {'source_run': args.run, 'source_head': args.head, 'seconds': weights,
               'case_seconds': case_seconds}
    if args.previous:
        previous = json.loads(args.previous.read_text(encoding='utf-8'))
        previous_run = previous['source_run']
        previous_head = previous['source_head']
        if (not isinstance(previous_run, int) or previous_run <= 0
                or previous_run == args.run or not isinstance(previous_head, str)
                or not re.fullmatch(r'[0-9a-f]{40}', previous_head)):
            parser.error('Previous profile must identify a distinct valid run and exact head')
        profile['seconds'] = blend_timings(weights, previous['seconds'], args.latest_weight)
        profile['case_seconds'] = blend_timings(case_seconds, previous.get('case_seconds', {}), args.latest_weight)
        profile['previous_source_run'] = previous_run
        profile['previous_source_head'] = previous_head
        profile['latest_weight'] = args.latest_weight
    args.output.write_text(json.dumps(profile, indent=2) + '\n', encoding='utf-8')
    print(f'Profiled {len(weights)} files from {len(args.reports)} reports')


if __name__ == '__main__':
    main()
