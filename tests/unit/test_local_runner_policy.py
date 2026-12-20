"""Deny-by-default policy tests for the Stage 1 local advisory runner."""
from __future__ import annotations

import contextlib
import io
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from tools.ci.check_repository import (
    LOCAL_RUNNER_ACTIVE_WORKFLOW,
    LOCAL_RUNNER_ALLOWLIST,
    LOCAL_RUNNER_GUARD,
    LOCAL_RUNNER_TEMPLATE,
    check_local_runner_template,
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
        '  push:\n'
        '    branches: [main]\n'
        '  merge_group:\n'
        '  workflow_dispatch:\n'
        f'{extra_trigger}'
        'permissions: {contents: read}\n'
        'concurrency:\n'
        '  group: local-${{ github.ref }}\n'
        '  cancel-in-progress: false\n'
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
        self.assertEqual(check_local_runner_template(ROOT), [])
        from tools.ci import check_repository as policy

        self.assertEqual(
            LOCAL_RUNNER_ALLOWLIST,
            {
                ('ci-local-advisory.yml', 'local-python'),
                ('ci-local-advisory.yml', 'local-web'),
                ('ci-local-advisory.yml', 'local-repository'),
            },
        )
        self.assertNotIn('pull_request', LOCAL_RUNNER_GUARD)
        self.assertIn("github.ref == 'refs/heads/main'", LOCAL_RUNNER_GUARD)
        self.assertIn('gh-readonly-queue/main/', LOCAL_RUNNER_GUARD)
        self.assertTrue((ROOT / LOCAL_RUNNER_TEMPLATE).is_file())
        self.assertTrue(LOCAL_RUNNER_TEMPLATE.endswith('.template'))
        self.assertFalse((ROOT / LOCAL_RUNNER_ACTIVE_WORKFLOW).exists())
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
        self.assertEqual(policy.LOCAL_RUNNER_ALLOWED_TRIGGERS, {'push', 'merge_group', 'workflow_dispatch'})
        self.assertFalse(policy.LOCAL_RUNNER_ALLOWED_TRIGGERS & policy.LOCAL_RUNNER_BANNED_TRIGGERS)

    def test_current_repository_has_no_active_local_runner_workflow(self):
        active_files = sorted((ROOT / '.github/workflows').glob('*.yml')) + sorted(
            (ROOT / '.github/workflows').glob('*.yaml')
        )
        self.assertTrue(active_files)
        for path in active_files:
            text = path.read_text(encoding='utf-8')
            self.assertNotIn('self-hosted', text, path.name)
            self.assertNotIn('mjobs-local', text, path.name)
            doc = yaml.load(text, Loader=yaml.BaseLoader)
            if isinstance(doc, dict):
                for job_id, job in (doc.get('jobs') or {}).items():
                    if isinstance(job, dict):
                        runs_on = job.get('runs-on')
                        self.assertIsInstance(runs_on, str, f'{path.name}/{job_id}')
                        self.assertNotIn('self-hosted', runs_on)
                        self.assertNotIn('mjobs-local', runs_on)
        template = (ROOT / LOCAL_RUNNER_TEMPLATE).read_text(encoding='utf-8')
        self.assertIn('[self-hosted, mjobs-local]', template)
        self.assertIn('TEMPLATE', template.splitlines()[0])
        attrs = (ROOT / '.gitattributes').read_text(encoding='utf-8')
        self.assertIn(f'{LOCAL_RUNNER_TEMPLATE} text eol=lf', attrs)
        runbook = (ROOT / 'infra/local-runner/README.md').read_text(encoding='utf-8')
        self.assertIn('after registration, restore the workflow in a separate small PR.', runbook)

    def test_current_repository_check_repository_passes(self):
        from tools.ci import check_repository
        out = io.StringIO()
        with mock.patch('sys.argv', ['check_repository']):
            with contextlib.redirect_stdout(out):
                code = check_repository.main()
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn('Public repository policy: PASS (0 errors)', out.getvalue())

    def test_deferred_template_activation_copy_passes_and_drift_is_rejected(self):
        template = ROOT / LOCAL_RUNNER_TEMPLATE
        self.assertTrue(template.is_file())
        self.assertTrue(any('missing' in e for e in check_local_runner_template(self.root)))
        dest = self.root / LOCAL_RUNNER_TEMPLATE
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(template, dest)
        self.assertEqual(check_local_runner_template(self.root), [])
        # Deferred: no active workflow in .github/workflows -> no local jobs.
        self.assertEqual(check_workflows(self.root), [])
        active = self.root / LOCAL_RUNNER_ACTIVE_WORKFLOW
        active.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(template, active)
        self.assertEqual(check_local_runner_template(self.root), [])
        # Restoration after registration needs no checker/allow-list change.
        self.assertEqual(check_workflows(self.root), [])
        active.write_text(active.read_text(encoding='utf-8') + '\n# drift\n', encoding='utf-8')
        errors = check_local_runner_template(self.root)
        self.assertTrue(any('must match' in e for e in errors), errors)
        active.write_text(minimal_workflow(job_id='not-allowed'), encoding='utf-8')
        self.assertTrue(check_workflows(self.root))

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
            'always': 'always()',
            'loosened_or_true': LOCAL_RUNNER_GUARD + ' || true',
            'added_pull_request': LOCAL_RUNNER_GUARD + " || github.event_name == 'pull_request'",
            'added_pr_target': LOCAL_RUNNER_GUARD + " || github.event_name == 'pull_request_target'",
            'dispatch_any_ref': LOCAL_RUNNER_GUARD.replace(
                "(github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main')",
                "github.event_name == 'workflow_dispatch'",
            ),
            'push_any_ref': LOCAL_RUNNER_GUARD.replace(
                "(github.event_name == 'push' && github.ref == 'refs/heads/main')",
                "github.event_name == 'push'",
            ),
            'merge_group_any_ref': LOCAL_RUNNER_GUARD.replace(
                " && startsWith(github.ref, 'refs/heads/gh-readonly-queue/main/')", ''
            ),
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
            'pull_request': '  pull_request:\n    branches: [main]\n',
            'pull_request_target': '  pull_request_target:\n    types: [opened]\n',
            'pull_request_review': '  pull_request_review:\n    types: [submitted]\n',
            'pull_request_review_comment': '  pull_request_review_comment:\n',
            'workflow_call': '  workflow_call:\n',
            'schedule': '  schedule:\n    - cron: "0 0 * * *"\n',
            'issue_comment': '  issue_comment:\n    types: [created]\n',
            'issues': '  issues:\n    types: [opened]\n',
            'workflow_run': '  workflow_run:\n    workflows: [CI - fast]\n    types: [completed]\n',
            'fork': '  fork:\n',
        }
        for kind, trigger in variants.items():
            with self.subTest(kind=kind):
                self.write('ci-local-advisory.yml', minimal_workflow(extra_trigger=trigger))
                errors = check_workflows(self.root)
                self.assertTrue(errors, kind)
                self.assertTrue(
                    any(('trigger' in error or 'privileged' in error) for error in errors), errors
                )
                self.assertTrue(
                    any('self-hosted runner label is forbidden' in error for error in errors), errors
                )

    def test_pull_request_only_local_workflow_is_denied_everywhere(self):
        pr_only = minimal_workflow().replace(
            '  push:\n    branches: [main]\n  merge_group:\n  workflow_dispatch:\n',
            '  pull_request:\n    branches: [main]\n',
        )
        for file_name in ('ci-local-advisory.yml', 'other.yml', 'other.yaml'):
            with self.subTest(file=file_name):
                self.write(file_name, pr_only)
                errors = check_workflows(self.root)
                self.assertTrue(
                    any(file_name in e and 'self-hosted runner label is forbidden' in e for e in errors),
                    errors,
                )
            (self.workflows / file_name).unlink()

    def test_list_and_string_pull_request_triggers_are_denied(self):
        for on_value in ('pull_request', '[pull_request, workflow_dispatch]', '[push, pull_request_target]'):
            with self.subTest(on=on_value):
                text = minimal_workflow()
                start = text.index('on:\n')
                end = text.index('permissions:')
                self.write('ci-local-advisory.yml', text[:start] + f'on: {on_value}\n' + text[end:])
                errors = check_workflows(self.root)
                self.assertTrue(
                    any('self-hosted runner label is forbidden' in e for e in errors), errors
                )

    def test_self_hosted_marker_cannot_be_smuggled_into_pull_request_workflows(self):
        pr_workflow = (
            'name: PR checks\n'
            'on:\n  pull_request:\n'
            'permissions: {contents: read}\n'
            'jobs:\n  smuggle:\n'
            '    runs-on: ubuntu-24.04\n'
            '    timeout-minutes: 5\n'
            '%s'
            '    steps:\n      - run: echo ok\n'
        )
        variants = {
            'matrix_label': (
                '    strategy:\n      matrix:\n        os: [ubuntu-24.04, self-hosted]\n'
            ),
            'step_condition': '    if: contains(runner.labels, \'mjobs-local\')\n',
            'env_value': '    env:\n      RUNNER: Self-Hosted\n',
        }
        for kind, extra in variants.items():
            with self.subTest(kind=kind):
                self.write('pr-checks.yml', pr_workflow % extra)
                errors = check_workflows(self.root)
                self.assertTrue(
                    any('self-hosted runner label is forbidden' in e for e in errors), errors
                )

    def test_reusable_local_workflow_cannot_be_called_from_pull_request(self):
        reusable = minimal_workflow(extra_trigger='  workflow_call:\n')
        self.write('ci-local-advisory.yml', reusable)
        caller = (
            'name: PR caller\n'
            'on:\n  pull_request:\n'
            'permissions: {contents: read}\n'
            'jobs:\n  call:\n    uses: ./.github/workflows/ci-local-advisory.yml\n'
        )
        self.write('caller.yml', caller)
        errors = check_workflows(self.root)
        self.assertTrue(any('workflow_call' in e for e in errors), errors)

    def test_push_trigger_must_be_main_only(self):
        for kind, push in {
            'tags': '  push:\n    tags: ["*"]\n',
            'any_branch': '  push:\n',
            'wildcard': '  push:\n    branches: ["**"]\n',
            'paths_filter': '  push:\n    branches: [main]\n    paths: [docs/**]\n',
        }.items():
            with self.subTest(kind=kind):
                text = minimal_workflow().replace('  push:\n    branches: [main]\n', push)
                self.write('ci-local-advisory.yml', text)
                errors = check_workflows(self.root)
                self.assertTrue(any('push trigger' in e for e in errors), errors)

    def test_hosted_pull_request_workflows_are_unaffected(self):
        self.write(
            'hosted.yml',
            'name: Hosted\n'
            'on:\n  pull_request:\n  push:\n    branches: [main]\n  workflow_dispatch:\n'
            'permissions: {contents: read}\n'
            'jobs:\n  check:\n    runs-on: ubuntu-24.04\n    timeout-minutes: 5\n'
            '    steps:\n      - run: echo ok\n',
        )
        self.assertEqual(check_workflows(self.root), [])

    def test_real_workflows_never_combine_pr_triggers_with_self_hosted(self):
        pr_triggers = {
            'pull_request', 'pull_request_target', 'pull_request_review',
            'pull_request_review_comment', 'workflow_call', 'workflow_run',
            'issue_comment', 'issues', 'schedule', 'fork',
        }
        checked = 0
        for path in sorted((ROOT / '.github/workflows').glob('*.y*ml')):
            doc = yaml.load(path.read_text(encoding='utf-8'), Loader=yaml.BaseLoader)
            on_value = doc.get('on', {})
            names = {on_value} if isinstance(on_value, str) else {str(k) for k in on_value}
            checked += 1
            for job_id, job in (doc.get('jobs') or {}).items():
                if isinstance(job, dict) and 'uses' not in job:
                    runs_on = job.get('runs-on')
                    self.assertIsInstance(runs_on, str, f'{path.name}/{job_id}')
                    self.assertNotRegex(runs_on, r'(?i)self-hosted|mjobs-local')
            if names & pr_triggers:
                self.assertNotRegex(path.read_text(encoding='utf-8'), r'(?i)self-hosted|mjobs-local')
        self.assertGreater(checked, 5)

    def test_deferred_template_is_validated_for_forbidden_triggers_and_guard(self):
        template_text = (ROOT / LOCAL_RUNNER_TEMPLATE).read_text(encoding='utf-8')
        dest = self.root / LOCAL_RUNNER_TEMPLATE
        dest.parent.mkdir(parents=True, exist_ok=True)
        variants = {
            'pull_request': template_text.replace(
                '  merge_group:\n', '  merge_group:\n  pull_request:\n', 1),
            'pull_request_target': template_text.replace(
                '  merge_group:\n', '  merge_group:\n  pull_request_target:\n', 1),
            'guard_pr': template_text.replace(
                "github.event_name == 'merge_group'", "github.event_name == 'pull_request'", 1),
            'new_job': template_text + (
                '  sneaky:\n    runs-on: [self-hosted, mjobs-local]\n    timeout-minutes: 5\n'
                '    steps:\n      - run: echo sneaky\n'),
        }
        for kind, text in variants.items():
            with self.subTest(kind=kind):
                self.assertNotEqual(text, template_text)
                dest.write_text(text, encoding='utf-8')
                errors = check_local_runner_template(self.root)
                self.assertTrue(errors, kind)
        dest.write_text(template_text, encoding='utf-8')
        self.assertEqual(check_local_runner_template(self.root), [])
        extra = dest.parent / 'other.yml.template'
        extra.write_text(
            'name: Other\non:\n  pull_request:\npermissions: {contents: read}\n'
            'jobs:\n  x:\n    runs-on: [self-hosted, mjobs-local]\n    steps:\n      - run: echo\n',
            encoding='utf-8',
        )
        errors = check_local_runner_template(self.root)
        self.assertTrue(any('other.yml.template' in e for e in errors), errors)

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

    def test_readme_documents_public_repository_safeguards(self):
        readme = (ROOT / 'infra/local-runner/README.md').read_text(encoding='utf-8')
        for phrase in (
            'Public repository threat model',
            'all_external_contributors',
            'repos/M-TechLabs/MJobs/actions/permissions/fork-pr-contributor-approval',
            'merge_group',
            'workflow_dispatch',
            'never pull_request',
            'no secrets',
        ):
            self.assertIn(phrase, readme)

    def test_readme_states_actual_ruleset_facts_without_overclaiming(self):
        readme = (ROOT / 'infra/local-runner/README.md').read_text(encoding='utf-8')
        for phrase in (
            'Live repository facts (verified 2026-12-20)',
            'Merge queue is live, so `merge_group` is an active trigger',
            'required_approving_review_count=0',
            'require_code_owner_review=false',
            'Activation gate',
            'Residual risk',
        ):
            self.assertIn(phrase, readme)
        for stale in (
            'merge_group` is currently inert',
            'merge queue is not enabled for this repository',
            'ruleset still requires PR review',
            'CODEOWNERS-protected',
        ):
            self.assertNotIn(stale, readme)
        template = (ROOT / LOCAL_RUNNER_TEMPLATE).read_text(encoding='utf-8')
        self.assertNotIn('reviewed merge-queue commits', template)


if __name__ == '__main__':
    unittest.main()
