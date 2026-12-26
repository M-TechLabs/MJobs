"""Offline plan and comparison helpers; never creates or registers resources."""
import hashlib
import json
from pathlib import Path
import xml.etree.ElementTree as ET

from contract import (PROFILE, PROXY_IMAGE, ROLES, RUNNER_TEMPLATE, SLOT_SHARDS, TOOLS_IMAGE,
                      Refusal, slot_labels)

PROXY_CONFIG = 'sha256:04520fc6c9c6ec2c37b18522f6683f40cf81235deb0216a18aee971d71c2af38'
PROXY_BINARY = 'c59f7d9df8817cda1b8fbfe16bd77e313f8c0674f1b44ecc8e47b03917e71be4'


def plan():
    root = Path(__file__).resolve().parent
    files = ('Dockerfile', 'contract.py', 'runtime.py', 'guard.py', 'job-started.sh',
             'input-binding.json', 'qualification.py', 'pilot_job.py')
    return {'schema': 1, 'status': 'NOT_RUN', 'activation': 'HOLD',
            'runner_image': None, 'tools_image': TOOLS_IMAGE,
            'runner_template_image': RUNNER_TEMPLATE, 'profile_sha256': PROFILE,
            'proxy': {'image': PROXY_IMAGE, 'config_digest': PROXY_CONFIG,
                      'binary_sha256': PROXY_BINARY, 'fresh_validation': 'NOT_RUN'},
            'recipe_inputs': {name: hashlib.sha256((root / name).read_bytes()).hexdigest()
                              for name in files},
            'jit_config_sha256': hashlib.sha256(
                (root.parent / 'jit-runner/jit_config.py').read_bytes()).hexdigest(),
            'slots': 2, 'roles': ROLES, 'networks': ['listener', 'executor', 'egress'],
            'slot_shards': {str(slot): shard for slot, shard in SLOT_SHARDS.items()},
            'slot_labels': {str(slot): list(slot_labels(slot)) for slot in SLOT_SHARDS},
            'deadline_seconds': 2100, 'registration': 'NOT_IMPLEMENTED_IN_THIS_LANE',
            'required_receipts': ['build', 'installed-inputs', 'fresh-capacity', 'network-and-cidrs',
                                  'proxy-two-slot-sa0-19', 'guard-and-isolation', 'exact-source-and-app',
                                  'collection-junit-parity', 'resource-and-queue-times', 'cleanup',
                                  'independent-final-head-review', 'trusted-input-and-ownership',
                                  'operator-window', 'job-attribution', 'artifact-upload', 'job-log-download']}


def validate_pair(requests):
    if len(requests) != 2:
        raise Refusal('exactly two qualification slots required')
    for request in requests:
        request.validate()
    # validate() pins each slot's shard, so both slots means exactly 0/5 and 1/4.
    if {r.slot for r in requests} != set(SLOT_SHARDS):
        raise Refusal('distinct slots and shards required')
    fields = ('request_id', 'source_sha', 'source_ref', 'profile_sha256', 'run_id', 'run_attempt')
    if any(getattr(requests[0], f) != getattr(requests[1], f) for f in fields):
        raise Refusal('pair must bind one source and baseline')


def junit_outcomes(raw):
    root = ET.fromstring(raw)
    outcomes = {}
    for case in root.iter('testcase'):
        identity = (case.attrib.get('classname'), case.attrib.get('name'))
        if not all(identity) or identity in outcomes:
            raise Refusal('missing or duplicate JUnit identity')
        states = [(child.tag, child.attrib.get('message', ''), child.text or '')
                  for child in case if child.tag in ('skipped', 'failure', 'error')]
        if any(state[0] in ('failure', 'error') for state in states):
            raise Refusal('JUnit contains failures')
        outcomes[identity] = states
    if not outcomes:
        raise Refusal('empty JUnit is not proof')
    return outcomes


def compare_outcomes(hosted_manifest, local_manifest, hosted_xml, local_xml):
    if (not isinstance(hosted_manifest, dict) or not hosted_manifest
            or local_manifest != hosted_manifest):
        raise Refusal('collection identities, order, exclusions or counts differ')
    expected, observed = junit_outcomes(hosted_xml), junit_outcomes(local_xml)
    if expected != observed:
        raise Refusal('JUnit identities, outcomes or skip reasons differ')
    return {'status': 'PASS_OUTCOME_COMPARISON_ONLY', 'testcases': len(observed),
            'skipped': sum(bool(states) for states in observed.values())}


if __name__ == '__main__':
    print(json.dumps(plan(), indent=2))
