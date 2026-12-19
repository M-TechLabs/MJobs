"""Deny-by-default policy tests for the Stage 1 local advisory runner."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tools.ci.check_repository import (
    LOCAL_RUNNER_ALLOWLIST,
    LOCAL_RUNNER_GUARD,
    check_workflows,
)

ROOT = Path(__file__).resolve().parents[2]
CHECKOUT = 'actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803'


def minimal_workflow(
    *,
    job_id: str = 'local-python',
    guard: str = LOCAL_RUNNER_GUARD,
    runs_on: str = '[self-hosted, mjobs-local]',
    name: str = 'Local CPU runner advisory',
    extra_trigger: str = '',
    extra_job: str = '',
    extra_job_lines: str = '',
) -> str:
    guard_line = f'    if: {guard}\n' if guard else ''
    return (
        f'name: {name}\n'
        'on:\n'
        '  pull_request:\n'
        '    branches: [main]\n'
        '    types: [opened, synchronize, reopened]\n'
        '  workflow_dispatch:\n'
        f'{extra_trigger}'
        'permissions: {contents: read}\n'
        'concurrency:\n'
        '  group: local-${{ github.event.pull_request.number || github.ref }}\n'
        "  cancel-in-progress: ${{ github.event_name == 'pull_request' }}\n"
        'jobs:\n'
        f'  {job_id}:\n'
        f'{guard_line}'
        f'    runs-on: {runs_on}\n'
        f'{extra_job_lines}'
        '    timeout-minutes: 10\n'
        '    steps:\n'
        f'      - uses: {CHECKOUT}\n'
        '        with:\n'
        '          persist-credentials: false\n'
        '      - run: echo ok\n'
        f'{extra_job}'
    )


class LocalRunnerPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workflows = self.root / '.github/workflows'
        self.workflows.mkdir(parents=True)

    def write(self, name: str, text: str) -> Path:
        path = self.workflows / name
        path.write_text(text, encoding='utf-8')
        return path

    def test_repository_advisory_workflow_passes_policy(self):
        self.assertEqual(check_workflows(ROOT), [])
        from tools.ci import check_repository as policy

        self.assertEqual(
            LOCAL_RUNNER_ALLOWLIST,
            {
                ('ci-local-advisory.yml', 'local-python'),
                ('ci-local-advisory.yml', 'local-web'),
                ('ci-local-advisory.yml', 'local-repository'),
            },
        )
        self.assertIn('github.event.pull_request.user.type != \'Bot\'', LOCAL_RUNNER_GUARD)
        self.assertIn('github.actor == github.repository_owner', LOCAL_RUNNER_GUARD)
        self.assertTrue((ROOT / '.github/workflows/ci-local-advisory.yml').is_file())
        codeowners = (ROOT / '.github/CODEOWNERS').read_text(encoding='utf-8')
        self.assertRegex(codeowners, r'(?m)^\.github/workflows/\*\*\s+@MulattoTech$')
        self.assertRegex(codeowners, r'(?m)^tools/ci/\*\*\s+@MulattoTech$')
        # The allowlisted workflow is not consumed by required or review gates.
        verified = (ROOT / 'tools/ci/verified_review.cjs').read_text(encoding='utf-8')
        self.assertNotIn('Local CPU runner advisory', verified)
        self.assertNotIn('local-python', verified)
        self.assertNotIn('ci-local-advisory.yml', verified)
        ci = (ROOT / '.github/workflows/ci.yml').read_text(encoding='utf-8')
        self.assertNotIn('ci-local-advisory', ci)
        self.assertNotIn('local-python', ci)
        self.assertTrue(policy.LOCAL_RUNNER_ALLOWED_TRIGGERS == {'pull_request', 'workflow_dispatch'})

    def test_minimal_allowlisted_workflow_is_accepted(self):
        self.write('ci-local-advisory.yml', minimal_workflow())
        self.assertEqual(check_workflows(self.root), [])

    def test_yaml_extension_workflows_are_scanned(self):
        self.write('evil.yaml', minimal_workflow(job_id='evil'))
        errors = check_workflows(self.root)
        self.assertTrue(any('personal runner' in error for error in errors), errors)
        self.write('evil.yaml', minimal_workflow())
        errors = check_workflows(self.root)
        self.assertTrue(any('evil.yaml' in error for error in errors), errors)

    def test_runs_on_bypasses_are_denied(self):
        variants = {
            'custom_label': 'mjobs-local',
            'self_hosted_only': 'self-hosted',
            'linux_list': '[Linux, X64]',
            'expression': "${{ format('[{0},{1}]', 'self-hosted', 'mjobs-local') }}",
            'matrix_expression': '${{ matrix.os }}',
            'mapping': '{group: default, labels: [self-hosted, mjobs-local]}',
            'self_hosted_list_a': '[self-hosted]',
            'self_hosted_list_b': '[self-hosted, mjobs-local, ubuntu-24.04]',
        }
        for kind, runs_on in variants.items():
            with self.subTest(kind=kind):
                self.write('ci-local-advisory.yml', minimal_workflow(runs_on=runs_on))
                self.assertTrue(check_workflows(self.root), kind)

    def test_matrix_strategy_cannot_route_to_local(self):
        text = minimal_workflow(runs_on='${{ matrix.os }}').replace(
            '    timeout-minutes: 10\n',
            '    strategy:\n      matrix:\n        os: [ubuntu-24.04, self-hosted]\n    timeout-minutes: 10\n',
        )
        self.write('ci-local-advisory.yml', text)
        errors = check_workflows(self.root)
        self.assertTrue(any('local runner runs-on' in error for error in errors), errors)

    def test_non_allowlisted_job_and_file_are_denied(self):
        self.write('ci-local-advisory.yml', minimal_workflow(job_id='not-allowed'))
        self.assertTrue(check_workflows(self.root))
        self.write('ci-local-advisory.yml', minimal_workflow())
        self.workflows.joinpath('other.yml').write_text(
            minimal_workflow(job_id='local-python'), encoding='utf-8'
        )
        self.assertTrue(any('personal runner' in error for error in check_workflows(self.root)))
        for kind, text in {
            'second_self_hosted_job': minimal_workflow(
                extra_job=(
                    '  sneaky:\n'
                    '    runs-on: [self-hosted, mjobs-local]\n'
                    '    timeout-minutes: 5\n'
                    '    steps:\n      - run: echo sneaky\n'
                )
            ),
        }.items():
            with self.subTest(kind=kind):
                self.write('ci-local-advisory.yml', text)
                self.assertTrue(check_workflows(self.root))

    def test_external_reusable_job_call_is_denied(self):
        text = minimal_workflow(
            extra_job=(
                '  external:\n'
                '    uses: attacker/repo/.github/workflows/pwn.yml@main\n'
            )
        )
        self.write('ci-local-advisory.yml', text)
        errors = check_workflows(self.root)
        self.assertTrue(any('external reusable workflow' in error for error in errors), errors)

    def test_guard_bypasses_are_denied(self):
        variants = {
            'missing': '',
            'removed_actor': LOCAL_RUNNER_GUARD.replace(' && github.actor == github.repository_owner', ''),
            'wrong_actor': LOCAL_RUNNER_GUARD.replace('github.repository_owner', "'someone'"),
            'removed_bot': LOCAL_RUNNER_GUARD.replace(" && github.event.pull_request.user.type != 'Bot'", ''),
            'removed_head_repo': LOCAL_RUNNER_GUARD.replace(
                " && github.event.pull_request.head.repo.full_name == github.repository", ''
            ),
            'loosened_or_true': LOCAL_RUNNER_GUARD + ' || true',
            'always': 'always()',
            'added_extra': LOCAL_RUNNER_GUARD + " || github.event_name == 'push'",
        }
        for kind, guard in variants.items():
            with self.subTest(kind=kind):
                self.write('ci-local-advisory.yml', minimal_workflow(guard=guard))
                errors = check_workflows(self.root)
                self.assertTrue(errors, kind)
                self.assertTrue(any('guard' in error for error in errors), errors)

    def test_secrets_environment_and_write_permissions_are_denied(self):
        variants = {
            'job_env_secret': '    env:\n      TOKEN: "${{ secrets.ANY_TOKEN }}"\n',
            'job_env_tojson': '    env:\n      JSON: "${{ toJSON(secrets) }}"\n',
            'job_env_secrets_index': "    env:\n      TOKEN: \"${{ secrets['ANY_TOKEN'] }}\"\n",
            'step_env_secret': (
                '    steps:\n'
                f'      - uses: {CHECKOUT}\n'
                '        with:\n          persist-credentials: false\n'
                '      - run: echo "${{ secrets.ANY_TOKEN }}"\n'
            ),
            'step_if_tojson': (
                '    steps:\n'
                '      - if: toJSON(secrets) != \'\'\n'
                '        run: echo ok\n'
            ),
            'environment': '    environment: production\n',
            'contents_write': '    permissions:\n      contents: write\n',
            'write_all': '    permissions: write-all\n',
            'secrets_key': '    secrets: inherit\n',
        }
        for kind, replacement in variants.items():
            with self.subTest(kind=kind):
                base = minimal_workflow()
                if kind in {'step_env_secret', 'step_if_tojson'}:
                    text = base.replace(
                        '    steps:\n'
                        f'      - uses: {CHECKOUT}\n'
                        '        with:\n          persist-credentials: false\n'
                        '      - run: echo ok\n',
                        replacement,
                    )
                elif kind == 'environment':
                    text = base.replace('    timeout-minutes: 10\n', replacement + '    timeout-minutes: 10\n')
                else:
                    text = base.replace('    timeout-minutes: 10\n', replacement + '    timeout-minutes: 10\n')
                self.write('ci-local-advisory.yml', text)
                errors = check_workflows(self.root)
                self.assertTrue(errors, kind)
                self.assertTrue(
                    any(('secret' in error or 'environment' in error or 'write' in error) for error in errors),
                    errors,
                )

    def test_cache_actions_and_cache_inputs_are_denied(self):
        variants = {
            'actions_cache': '      - uses: actions/cache@' + 'a' * 40 + '\n',
            'actions_cache_restore': '      - uses: actions/cache/restore@' + 'a' * 40 + '\n',
            'third_party_cache': '      - uses: Swatinem/rust-cache@' + 'a' * 40 + '\n',
            'setup_node_cache_input': (
                '      - uses: actions/setup-node@' + 'a' * 40 + '\n'
                '        with:\n          cache: npm\n'
            ),
        }
        for kind, step in variants.items():
            with self.subTest(kind=kind):
                text = minimal_workflow().replace('      - run: echo ok\n', step + '      - run: echo ok\n')
                self.write('ci-local-advisory.yml', text)
                errors = check_workflows(self.root)
                self.assertTrue(any('cache' in error for error in errors), errors)

    def test_workflow_triggers_are_restricted(self):
        variants = {
            'push': '  push:\n    branches: [main]\n',
            'schedule': '  schedule:\n    - cron: "0 0 * * *"\n',
            'merge_group': '  merge_group:\n',
            'issue_comment': '  issue_comment:\n    types: [created]\n',
            'workflow_run': '  workflow_run:\n    workflows: [CI - fast]\n    types: [completed]\n',
            'pull_request_target': '  pull_request_target:\n    types: [opened]\n',
        }
        for kind, trigger in variants.items():
            with self.subTest(kind=kind):
                self.write('ci-local-advisory.yml', minimal_workflow(extra_trigger=trigger))
                errors = check_workflows(self.root)
                self.assertTrue(errors, kind)
                self.assertTrue(
                    any(('trigger' in error or 'privileged' in error) for error in errors), errors
                )

    def test_workflow_name_cannot_match_ci_fast_or_workflow_run(self):
        self.write('ci-local-advisory.yml', minimal_workflow(name='CI - fast'))
        errors = check_workflows(self.root)
        self.assertTrue(any('workflow name' in error for error in errors), errors)

        self.workflows.joinpath('ci-local-advisory.yml').write_text(
            minimal_workflow(name='Local CPU runner advisory'), encoding='utf-8'
        )
        self.write(
            'observer.yml',
            'name: Observer\n'
            'on:\n  workflow_run:\n    workflows: [Local CPU runner advisory]\n    types: [completed]\n'
            'permissions: {contents: read}\n'
            'jobs:\n  observe:\n    runs-on: ubuntu-24.04\n    timeout-minutes: 5\n'
            '    steps:\n      - run: echo observe\n',
        )
        errors = check_workflows(self.root)
        self.assertTrue(any('workflow_run' in error or 'workflow name' in error for error in errors), errors)

    def test_local_job_cannot_be_in_ci_required_needs(self):
        self.write('ci-local-advisory.yml', minimal_workflow())
        self.write(
            'ci.yml',
            'name: CI - fast\n'
            'on:\n  pull_request:\n  push:\npermissions: {contents: read}\n'
            'jobs:\n  required:\n    runs-on: ubuntu-24.04\n    timeout-minutes: 5\n'
            '    needs: [local-python]\n'
            '    steps:\n      - run: echo required\n',
        )
        errors = check_workflows(self.root)
        self.assertTrue(any('local runner jobs must not be in ci.yml required needs' in error for error in errors), errors)

    def test_policy_is_documented_as_lint_reviewer_aid_not_runtime_control(self):
        readme = (ROOT / 'infra/local-runner/README.md').read_text(encoding='utf-8')
        self.assertIn('lint/reviewer aid', readme.lower())
        self.assertIn('not a runtime security control', readme.lower())


if __name__ == '__main__':
    unittest.main()
