"""Offline regression tests for public-repository verification helpers."""
import tempfile
import unittest
from pathlib import Path

from tools.ci.check_repository import (
    check_acceptance_dashboard_gate,
    check_fast_skip_contract,
    check_markdown,
    check_required_ci,
    check_workflows,
)
from tools.ci.release_gate import unmet
from tools.ci.run_shard import select_files, weighted_groups
from tools.ci.test_summary import summarize
from tools.ownership_index import check_index


class PublicCITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)

    def test_repository_job_uses_minimal_pinned_dependencies(self):
        import yaml

        root = Path(__file__).resolve().parents[2]
        requirements = (root / '.github/test-requirements.txt').read_text(encoding='utf-8').splitlines()
        yaml_pin = next(line for line in requirements if line.startswith('PyYAML=='))
        jobs = yaml.load((root / '.github/workflows/ci.yml').read_text(encoding='utf-8'),
                         Loader=yaml.BaseLoader)['jobs']
        commands = [step.get('run', '') for step in jobs['repository']['steps']]
        install = [command for command in commands if 'pip install' in command]
        self.assertEqual(install, [
            f'python -m tools.ci.preinstalled python -- python -m pip install {yaml_pin} '
            '-r .github/docs-requirements.txt',
        ])
        self.assertIn('python -m tools.ci.check_repository', commands)
        self.assertIn('python -m tools.site.build', commands)
        self.assertIn('git diff --check HEAD^ HEAD', commands)

    def test_links_check_real_targets_without_network(self):
        (self.root / 'README.md').write_text('[good](there.md) [web](https://example.com) [bad](absent.md)', encoding='utf-8')
        (self.root / 'there.md').write_text('# here', encoding='utf-8')
        result = check_markdown(self.root, ['README.md'])
        self.assertEqual(len(result), 1)
        self.assertIn('absent.md', result[0])

    def test_links_cannot_escape_checkout(self):
        (self.root / 'README.md').write_text('[bad](../outside.md)', encoding='utf-8')
        self.assertTrue(check_markdown(self.root, ['README.md']))

    def test_ownership_index_freshness_is_read_only(self):
        current, message = check_index(self.root)
        self.assertFalse(current)
        self.assertIn('missing', message)

    def test_shards_cover_every_test_once(self):
        folder = self.root / 'tests/browser'
        folder.mkdir(parents=True)
        for number in range(11):
            (folder / f'test_{number:02}.py').write_text('')
        groups = [select_files(self.root, 'browser', index, 4) for index in range(4)]
        flat = [item for group in groups for item in group]
        self.assertEqual(len(flat), 11)
        self.assertEqual(len(set(flat)), 11)
        self.assertEqual(groups[0], select_files(self.root, 'browser', 0, 4))

    def test_weighted_shards_preserve_inventory_and_balance(self):
        files = [f'test_{i}.py' for i in range(6)]
        weights = dict(zip(files, [90, 1, 1, 80, 1, 1]))
        groups = weighted_groups(files, 3, weights)
        self.assertEqual(sorted(p for g in groups for p in g), sorted(files))
        self.assertTrue(all(groups))
        self.assertEqual(groups, weighted_groups(list(reversed(files)), 3, weights))
        self.assertLessEqual(max(sum(weights[p] for p in g) for g in groups), 90)

    def test_weighted_shards_include_unknown_and_invalid_timings(self):
        files = ['a', 'b', 'c', 'd']
        groups = weighted_groups(files, 3, {'a': 5, 'b': float('nan'), 'c': -1})
        self.assertEqual(sorted(p for g in groups for p in g), files)
        self.assertTrue(all(groups))

    def test_nested_and_suffix_tests_are_not_omitted(self):
        folder = self.root / 'tests/integration/nested'
        folder.mkdir(parents=True)
        (folder / 'test_nested.py').write_text('')
        (folder / 'suffix_test.py').write_text('')
        selected = select_files(self.root, 'integration', 0, 1)
        self.assertEqual(len(selected), 2)

    def test_real_socket_timing_files_run_first_without_rebucketing(self):
        folder = self.root / 'tests/integration'
        folder.mkdir(parents=True)
        names = [f'test_pre_{number:02}.py' for number in range(7)] + [
            'test_source_adapter_connect_cancellation.py',
            'test_source_adapter_connect_helper_a.py',
            'test_source_adapter_connect_helper_b.py',
            'test_source_http_socket_budget.py',
            'test_tail.py',
        ]
        for name in names:
            (folder / name).write_text('')

        all_files = sorted((folder / name).relative_to(self.root).as_posix() for name in names)
        priority = [
            'tests/integration/test_source_http_socket_budget.py',
            'tests/integration/test_source_adapter_connect_cancellation.py',
        ]
        target_shards = {
            index for index in range(3)
            if all(path in [candidate for n, candidate in enumerate(all_files) if n % 3 == index]
                   for path in priority)
        }
        self.assertEqual(target_shards, {1})
        for index in range(3):
            with self.subTest(index=index):
                expected_membership = [path for n, path in enumerate(all_files) if n % 3 == index]
                selected = select_files(self.root, 'integration', index, 3)
                self.assertEqual(set(selected), set(expected_membership))
                selected_priority = [path for path in priority if path in expected_membership]
                if index in target_shards:
                    self.assertEqual(selected_priority, priority)
                self.assertEqual(selected[:len(selected_priority)], selected_priority)
                self.assertEqual(selected[len(selected_priority):],
                                 sorted(path for path in expected_membership if path not in priority))

    def test_weighted_integration_priority_preserves_split_target_membership(self):
        import json
        from tools.ci.integration_split import RECOVERY_FILE, SPLIT_NODES, target_weights, invocation

        paths = [
            'tests/integration/test_a.py',
            'tests/integration/test_b.py',
            'tests/integration/test_source_adapter_connect_cancellation.py',
            'tests/integration/test_source_http_socket_budget.py',
            RECOVERY_FILE,
        ]
        for path in paths:
            p = self.root / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.touch()
        priority = [paths[3], paths[2]]
        profile = self.root / 'tools/ci/integration_timings.json'
        profile.parent.mkdir(parents=True)
        timings = dict(zip(paths, [9, 5, 39, 44, 305]))
        cases = dict.fromkeys(SPLIT_NODES, 152)
        profile.write_text(json.dumps({'seconds': timings, 'case_seconds': cases}))
        targets, weights = target_weights(sorted(paths), timings, cases)
        for count in (1, 2, 3, 4):
            before = weighted_groups(targets, count, weights,
                                     parallel_nodes=frozenset(SPLIT_NODES))
            after = [select_files(self.root, 'integration', i, count) for i in range(count)]
            with self.subTest(count=count):
                self.assertEqual(sorted(t for g in after for t in g), sorted(targets))
                for old, new in zip(before, after):
                    self.assertEqual(set(old), set(new))
                    front = [p for p in priority if p in old]
                    self.assertEqual(new, front + [p for p in old if p not in priority])
                    self.assertEqual(set(invocation(old)[0]), set(invocation(new)[0]))
                    self.assertEqual(invocation(old)[1], invocation(new)[1])

    def test_invalid_shards_rejected(self):
        for args in [('browser', 4, 4), ('unknown', 0, 1), ('browser', -1, 4)]:
            with self.assertRaises(ValueError):
                select_files(self.root, *args)

    def test_browser_profile_changes_assignment_without_losing_files(self):
        import json

        folder = self.root / 'tests/browser'
        folder.mkdir(parents=True)
        profile = self.root / 'tools/ci/browser_timings.json'
        profile.parent.mkdir(parents=True)
        paths = [f'tests/browser/test_{i}.py' for i in range(6)]
        for path in paths:
            (self.root / path).touch()
        profile.write_text(json.dumps({'seconds': dict(zip(paths, [100, 1, 100, 1, 1, 1]))}))
        groups = [select_files(self.root, 'browser', index, 2) for index in range(2)]
        self.assertEqual(sorted(path for group in groups for path in group), paths)
        self.assertFalse({paths[0], paths[2]} <= set(groups[0]))
        self.assertFalse({paths[0], paths[2]} <= set(groups[1]))

    def test_junit_counts_keep_failures_and_skips(self):
        path = self.root / 'x.xml'
        path.write_text('<testsuites><testsuite tests="10" failures="2" errors="1" skipped="3"/></testsuites>')
        self.assertEqual(summarize(path), {'tests': 10, 'failures': 2, 'errors': 1, 'skipped': 3})

    def test_privileged_or_unpinned_workflow_is_rejected(self):
        folder = self.root / '.github/workflows'
        folder.mkdir(parents=True)
        (folder / 'bad.yml').write_text('on: pull_request_target\npermissions: {contents: write}\njobs:\n  bad:\n    runs-on: self-hosted\n    steps:\n      - uses: actions/checkout@main\n')
        errors = check_workflows(self.root)
        self.assertTrue(any('privileged' in error for error in errors))
        self.assertTrue(any('SHA-pinned' in error for error in errors))
        self.assertTrue(any('personal runner' in error for error in errors))

    def test_local_runner_exception_only_accepts_the_exact_reviewed_workflow(self):
        folder = self.root / '.github/workflows'
        folder.mkdir(parents=True)
        actual_workflows = Path(__file__).resolve().parents[2] / '.github/workflows'
        cases = [('local-runner-pilot.yml', 'shell-smoke'),
                 ('local-runner-benchmark.yml', 'integration-shard'),
                 ('local-runner-main-integration.yml', 'main-integration')]
        for filename, job in cases:
            with self.subTest(workflow=filename):
                path = folder / filename
                copied = folder / 'different.yml'
                reviewed = (actual_workflows / filename).read_text('utf-8')
                path.write_text(reviewed, encoding='utf-8')
                self.assertEqual(check_workflows(self.root), [])

                copied.write_text(reviewed, encoding='utf-8')
                self.assertIn(f'different.yml/{job}: public CI must not use a personal runner',
                              check_workflows(self.root))
                copied.unlink()

                path.write_text(reviewed.replace('workflow_dispatch:', 'pull_request:', 1), encoding='utf-8')
                errors = check_workflows(self.root)
                self.assertIn(f'{filename}: local runner workflow differs from the reviewed workflow', errors)
                self.assertIn(f'{filename}/{job}: public CI must not use a personal runner', errors)
                path.unlink()

    def test_local_runner_workflows_require_workflow_dispatch_empty_permissions_and_no_secrets(self):
        folder = self.root / '.github/workflows'
        folder.mkdir(parents=True)
        actual_workflows = Path(__file__).resolve().parents[2] / '.github/workflows'
        for filename in ('local-runner-pilot.yml', 'local-runner-benchmark.yml',
                         'local-runner-main-integration.yml'):
            reviewed = (actual_workflows / filename).read_text('utf-8')
            path = folder / filename
            with self.subTest(workflow=filename, change='permissions'):
                path.write_text(
                    reviewed.replace('permissions: {}', 'permissions: {contents: read}', 1),
                    encoding='utf-8',
                )
                errors = check_workflows(self.root)
                self.assertIn(f'{filename}: local runner workflow must use empty token permissions',
                              errors)
                self.assertIn(f'{filename}: local runner workflow differs from the reviewed workflow',
                              errors)
            with self.subTest(workflow=filename, change='trigger'):
                path.write_text(reviewed.replace('workflow_dispatch:', 'pull_request:', 1),
                                encoding='utf-8')
                errors = check_workflows(self.root)
                self.assertIn(f'{filename}: local runner workflow may only trigger on workflow_dispatch',
                              errors)
            with self.subTest(workflow=filename, change='secrets'):
                path.write_text(reviewed + '\n# ${{ secrets.TOKEN }}\n', encoding='utf-8')
                errors = check_workflows(self.root)
                self.assertIn(f'{filename}: local runner workflow must not reference secrets',
                              errors)
            path.unlink()

    def test_benchmark_dispatch_defaults_to_one_shard(self):
        import yaml

        root = Path(__file__).resolve().parents[2]
        workflow = yaml.load(
            (root / '.github/workflows/local-runner-benchmark.yml').read_text('utf-8'),
            Loader=yaml.BaseLoader,
        )
        self.assertEqual(set(workflow['on']), {'workflow_dispatch'})
        workflow_inputs = workflow['on']['workflow_dispatch']['inputs']
        route = workflow_inputs['runner_label']
        self.assertEqual(route['required'], 'true')
        self.assertEqual(route['type'], 'string')
        self.assertEqual(workflow_inputs['expected_runners']['required'], 'true')
        mode = workflow_inputs['shard_mode']
        self.assertEqual(mode['default'], 'single')
        self.assertEqual(mode['options'], ['single', 'pair'])
        job = workflow['jobs']['integration-shard']
        self.assertIn("startsWith(inputs.runner_label, 'mjobs-shard-route-')", job['if'])
        self.assertEqual(job['runs-on'], ['self-hosted', 'linux', 'x64', 'mjobs-shard-benchmark',
                                          '${{ inputs.runner_label }}'])
        strategy = job['strategy']
        self.assertEqual(strategy['max-parallel'], '2')
        self.assertEqual(strategy['matrix']['index'],
                         "${{ fromJSON(inputs.shard_mode == 'pair' && '[1,2]' || '[1]') }}")

    def test_benchmark_dispatch_inputs_match_registered_routing_label(self):
        from tools.ci.benchmark_route import BENCHMARK_LABEL, ROUTE_PREFIX, dispatch_inputs, routing_labels

        fresh = ROUTE_PREFIX + '1' * 32
        inputs = dispatch_inputs(fresh, 'single', ['owned-runner-1'])
        self.assertIn(BENCHMARK_LABEL, routing_labels(fresh))
        self.assertIn(inputs['runner_label'], routing_labels(fresh))
        self.assertEqual(inputs['expected_runners'], 'owned-runner-1')
        pair = dispatch_inputs(fresh, 'pair', ['owned-runner-1', 'owned-runner-2'])
        self.assertEqual(pair['expected_runners'], 'owned-runner-1,owned-runner-2')
        for route, mode, names in (
            (ROUTE_PREFIX, 'single', ['owned-runner-1']),
            (fresh, 'single', ['*']),
            (fresh, 'pair', ['owned-runner-1', 'owned-runner-1']),
            (fresh, 'pair', ['owned-runner-1']),
        ):
            with self.subTest(route=route, mode=mode, names=names), self.assertRaises(ValueError):
                dispatch_inputs(route, mode, names)

    def test_current_main_workload_workflow_is_fixed_and_guarded(self):
        import yaml
        from tools.ci.fleet_workload import (
            ROUTE_PREFIX,
            WORKFLOW_FILE,
            WORKLOAD_CHROMIUM,
            WORKLOAD_LABEL,
            WORKLOAD_REF_FULL,
            WORKLOAD_SHARD_COUNT,
            WORKLOAD_SHARDS,
            WORKLOAD_SOURCE,
        )

        root = Path(__file__).resolve().parents[2]
        self.assertEqual(WORKFLOW_FILE, 'local-runner-main-integration.yml')
        self.assertEqual(WORKLOAD_SHARD_COUNT, 8)
        self.assertEqual(WORKLOAD_SHARDS, (1, 2))
        path = root / '.github/workflows' / WORKFLOW_FILE
        source = path.read_text('utf-8')
        workflow = yaml.load(source, Loader=yaml.BaseLoader)
        self.assertEqual(set(workflow['on']), {'workflow_dispatch'})
        inputs = workflow['on']['workflow_dispatch']['inputs']
        self.assertEqual(set(inputs), {'runner_label', 'expected_runners', 'expected_main_sha'})
        for spec in inputs.values():
            self.assertEqual(spec['required'], 'true')
            self.assertEqual(spec['type'], 'string')
        self.assertEqual(workflow['permissions'], {})
        job = workflow['jobs']['main-integration']
        condition = ' '.join(job['if'].split())
        for guard in (
            "github.repository == 'M-TechLabs/MJobs'",
            "github.ref == 'refs/heads/main'",
            "github.event_name == 'workflow_dispatch'",
            'github.run_attempt == 1',
            'github.sha == inputs.expected_main_sha',
            f"github.workflow_ref == '{WORKLOAD_REF_FULL}'",
            f"startsWith(inputs.runner_label, '{ROUTE_PREFIX}')",
        ):
            self.assertIn(guard, condition)
        self.assertEqual(
            job['runs-on'],
            ['self-hosted', 'linux', 'x64', WORKLOAD_LABEL, '${{ inputs.runner_label }}'],
        )
        strategy = job['strategy']
        self.assertEqual(strategy['max-parallel'], '2')
        self.assertEqual(strategy['fail-fast'], 'false')
        self.assertEqual(strategy['matrix']['index'], ['1', '2'])
        self.assertEqual(job['timeout-minutes'], '30')
        steps = job['steps']
        self.assertTrue(all('uses' not in step for step in steps))
        self.assertEqual(len(steps), 1)
        env = steps[0]['env']
        self.assertEqual(env['WORKLOAD_SHARD'], '${{ matrix.index }}')
        self.assertEqual(env['EXPECTED_MAIN_SHA'], '${{ inputs.expected_main_sha }}')
        self.assertEqual(env['EXPECTED_WORKLOAD_RUNNERS'], '${{ inputs.expected_runners }}')
        self.assertEqual(env['ACTUAL_WORKLOAD_RUNNER'], '${{ runner.name }}')
        script = steps[0]['run']
        for needle in (
            'mjobs-main-route-[0-9a-f]{32}',
            "test \"$WORKFLOW_SHA\" = \"$EXPECTED_MAIN_SHA\"",
            "test \"${GITHUB_REPOSITORY,,}\" = 'm-techlabs/mjobs'",
            "test \"$GITHUB_REF\" = 'refs/heads/main'",
            "test \"$GITHUB_EVENT_NAME\" = 'workflow_dispatch'",
            "test \"$GITHUB_RUN_ATTEMPT\" = '1'",
            f"test \"$GITHUB_WORKFLOW_REF\" = '{WORKLOAD_REF_FULL}'",
            'test "$(id -u)" -ne 0',
            'test ! -S /var/run/docker.sock',
            f"Path('{WORKLOAD_SOURCE}')",
            f"PLAYWRIGHT_BROWSERS_PATH='{WORKLOAD_CHROMIUM}'",
            "'--suite', 'integration'",
            "'--index', index",
            "'--count', '8'",
            "'--hosted'",
            'MJOBS_SHARD_START=',
            'MJOBS_SHARD_FINISH=',
            'MJOBS_SHARD_VERIFIED=',
        ):
            self.assertIn(needle, script)
        self.assertNotIn('secrets.', source)
        self.assertNotIn('pull_request', source)
        self.assertNotIn('merge_group', source)
        self.assertNotIn('workflow_run', source)

    def test_current_main_workload_dispatch_inputs_and_labels(self):
        from tools.ci.fleet_workload import (
            ROUTE_PREFIX,
            WORKLOAD_LABEL,
            dispatch_inputs,
            routing_labels,
        )

        fresh = ROUTE_PREFIX + 'a' * 32
        sha = 'c' * 40
        labels = routing_labels(fresh)
        self.assertIn(WORKLOAD_LABEL, labels)
        self.assertIn(fresh, labels)
        inputs = dispatch_inputs(fresh, sha, ['owned-runner-1', 'owned-runner-2'])
        self.assertEqual(inputs, {
            'runner_label': fresh,
            'expected_main_sha': sha,
            'expected_runners': 'owned-runner-1,owned-runner-2',
        })
        for route, main_sha, names in (
            (ROUTE_PREFIX, sha, ['owned-runner-1', 'owned-runner-2']),
            ('mjobs-shard-route-' + 'a' * 32, sha, ['owned-runner-1', 'owned-runner-2']),
            (fresh, sha[:-1], ['owned-runner-1', 'owned-runner-2']),
            (fresh, sha.upper(), ['owned-runner-1', 'owned-runner-2']),
            (fresh, sha, ['owned-runner-1']),
            (fresh, sha, ['owned-runner-1', 'owned-runner-1']),
            (fresh, sha, ['owned-runner-1', 'owned-runner-2', 'owned-runner-3']),
            (fresh, sha, ['owned-runner-1', '*']),
            (fresh, sha, ['owned-runner-1', 'owned-runner-2,owned-runner-3']),
        ):
            with self.subTest(route=route, main_sha=main_sha, names=names), \
                    self.assertRaises(ValueError):
                dispatch_inputs(route, main_sha, names)

    def test_group_only_runner_in_yaml_is_rejected(self):
        folder = self.root / '.github/workflows'
        folder.mkdir(parents=True)
        (folder / 'group-only.yaml').write_text(
            'on: workflow_dispatch\npermissions: {contents: read}\njobs:\n'
            '  smoke:\n    runs-on: {group: dedicated}\n    timeout-minutes: 5\n'
            '    steps:\n      - run: true\n', encoding='utf-8',
        )
        self.assertIn('group-only.yaml/smoke: public CI must not use a personal runner',
                      check_workflows(self.root))

    def test_self_hosted_runner_labels_are_case_insensitive(self):
        folder = self.root / '.github/workflows'
        folder.mkdir(parents=True)
        (folder / 'runner-label.yml').write_text(
            'on: workflow_dispatch\npermissions: {contents: read}\njobs:\n'
            '  smoke:\n    runs-on: [Self-Hosted, linux, x64]\n    timeout-minutes: 5\n'
            '    steps:\n      - run: true\n', encoding='utf-8',
        )
        self.assertIn('runner-label.yml/smoke: public CI must not use a personal runner',
                      check_workflows(self.root))

    def test_public_runner_requires_a_known_hosted_label(self):
        folder = self.root / '.github/workflows'
        folder.mkdir(parents=True)
        for selector in ('${{ inputs.runner }}', 'custom-runner', '{labels: custom-runner}'):
            with self.subTest(selector=selector):
                (folder / 'runner-selection.yml').write_text(
                    'on: workflow_dispatch\npermissions: {contents: read}\njobs:\n'
                    f'  smoke:\n    runs-on: {selector}\n    timeout-minutes: 5\n'
                    '    steps:\n      - run: true\n', encoding='utf-8',
                )
                self.assertIn('runner-selection.yml/smoke: public CI must not use a personal runner',
                              check_workflows(self.root))

    def test_workflow_run_cannot_load_pull_request_code_or_artifacts(self):
        folder = self.root / '.github/workflows'
        folder.mkdir(parents=True)
        (folder / 'bad-review.yml').write_text(
            'on: workflow_run\npermissions: {contents: read}\njobs:\n'
            '  review:\n    runs-on: ubuntu-24.04\n    timeout-minutes: 5\n'
            '    steps:\n      - uses: actions/checkout@' + 'a' * 40 + '\n'
            '        with: {ref: untrusted, persist-credentials: false}\n'
            '      - uses: actions/download-artifact@' + 'a' * 40 + '\n')
        errors = check_workflows(self.root)
        self.assertTrue(any('trusted main' in error for error in errors))
        self.assertTrue(any('PR artifacts' in error for error in errors))

    def test_release_gate_rejects_partial_and_empty_acceptance(self):
        rows = [{'id': 'A', 'priority': 'P0', 'status': 'PASS'},
                {'id': 'B', 'priority': 'P1', 'status': 'PARTIAL'},
                {'id': 'C', 'priority': 'P4', 'status': 'NOT_RUN'}]
        self.assertEqual(unmet(rows, 'p0p1'), ['B'])
        self.assertEqual(unmet(rows, 'all'), ['B', 'C'])
        self.assertTrue(unmet([], 'all'))

    def test_safe_readonly_workflow_is_accepted(self):
        folder = self.root / '.github/workflows'
        folder.mkdir(parents=True)
        (folder / 'good.yml').write_text('on: pull_request\npermissions: {contents: read}\njobs:\n  good:\n    runs-on: ubuntu-24.04\n    timeout-minutes: 5\n    steps:\n      - run: echo pass\n')
        self.assertEqual(check_workflows(self.root), [])

    def write_acceptance_dashboard_workflow(
        self, *, include_check=True, condition=False, continue_on_error=False,
    ):
        folder = self.root / '.github/workflows'
        folder.mkdir(parents=True, exist_ok=True)
        steps = []
        if include_check:
            step = '      - name: Validate generated progress\n'
            if condition:
                step += "        if: steps.acceptance.outputs.changed == 'true'\n"
            if continue_on_error:
                step += '        continue-on-error: true\n'
            step += '        run: python -m tools.verification.progress_dashboard --check\n'
            steps.append(step)
        (folder / 'ci.yml').write_text(
            "jobs:\n  changes:\n    outputs:\n      heavy: true\n"
            "  python:\n    needs: changes\n"
            "    if: (github.event_name != 'pull_request' && github.event_name != 'merge_group') || "
            "((github.event_name == 'pull_request' && github.event.pull_request.draft == false || "
            "github.event_name == 'merge_group') && needs.changes.outputs.heavy == 'true')\n"
            "    steps:\n" + ''.join(steps), encoding='utf-8'
        )

    def test_dashboard_freshness_workflow_gate_accepts_unconditional_check(self):
        self.write_acceptance_dashboard_workflow()

        self.assertEqual(check_acceptance_dashboard_gate(self.root), [])

    def test_dashboard_freshness_workflow_gate_rejects_missing_check(self):
        self.write_acceptance_dashboard_workflow(include_check=False)

        self.assertTrue(check_acceptance_dashboard_gate(self.root))

    def test_dashboard_gate_rejects_conditional_skipping_of_generated_view_validation(self):
        # A generated dashboard/card edit can be stale without changing either
        # canonical matrix. The mandatory verifier cannot be selected by that diff.
        self.write_acceptance_dashboard_workflow(condition=True)

        errors = check_acceptance_dashboard_gate(self.root)

        self.assertTrue(errors, "The mandatory dashboard check must not be skipped")

    def test_dashboard_freshness_failure_must_not_be_ignored(self):
        self.write_acceptance_dashboard_workflow(continue_on_error=True)

        errors = check_acceptance_dashboard_gate(self.root)

        self.assertTrue(any('must fail CI' in error for error in errors), errors)

    def test_printing_dashboard_command_does_not_count_as_verification(self):
        self.write_acceptance_dashboard_workflow()
        path = self.root / '.github/workflows/ci.yml'
        path.write_text(path.read_text(encoding='utf-8').replace(
            'run: python -m tools.verification.progress_dashboard --check',
            'run: echo python -m tools.verification.progress_dashboard --check',
        ), encoding='utf-8')

        self.assertTrue(check_acceptance_dashboard_gate(self.root))

    def test_ready_for_review_cannot_cancel_an_inflight_pr_run(self):
        folder = self.root / '.github/workflows'
        folder.mkdir(parents=True)
        (folder / 'duplicate.yml').write_text(
            'on:\n  pull_request:\n    types: [opened, synchronize, ready_for_review]\n'
            'permissions: {contents: read}\n'
            'concurrency: {group: pr-check, cancel-in-progress: true}\n'
            'jobs:\n  check:\n    runs-on: ubuntu-24.04\n    timeout-minutes: 5\n'
            '    steps:\n      - run: echo check\n', encoding='utf-8')

        errors = check_workflows(self.root)

        self.assertTrue(any('ready_for_review' in error and 'cancel' in error
                            for error in errors), errors)

    def test_shared_serialized_pr_concurrency_is_accepted(self):
        folder = self.root / '.github/workflows'
        folder.mkdir(parents=True)
        (folder / 'shared-review.yml').write_text(
            'on:\n  pull_request:\n    types: [opened, synchronize, reopened, ready_for_review]\n'
            'permissions: {contents: read}\n'
            'concurrency: {group: shared-review-global, cancel-in-progress: false}\n'
            'jobs:\n  review:\n    runs-on: ubuntu-24.04\n    timeout-minutes: 10\n'
            '    steps:\n      - run: echo review\n', encoding='utf-8')

        self.assertEqual(check_workflows(self.root), [])

    def test_fast_skip_contract_accepts_exact_head_draft_and_docs_scopes(self):
        repo = Path(__file__).resolve().parents[2]
        ci = (repo / '.github/workflows/ci.yml').read_text('utf-8')
        folder = self.root / '.github/workflows'
        folder.mkdir(parents=True)
        (folder / 'ci.yml').write_text(ci, encoding='utf-8')
        tools = self.root / 'tools/ci'
        tools.mkdir(parents=True)
        (tools / 'sibling_gates.py').write_text(
            (repo / 'tools/ci/sibling_gates.py').read_text('utf-8'), encoding='utf-8')
        self.assertEqual(check_fast_skip_contract(self.root), [])
        (folder / 'ci.yml').write_text(ci.replace("needs.changes.outputs.heavy == 'true'", 'false', 1), encoding='utf-8')
        self.assertTrue(check_fast_skip_contract(self.root))

    def test_comment_only_review_permission_exception_stays_narrow(self):
        folder = self.root / '.github/workflows'
        folder.mkdir(parents=True)
        guard = ('github.event.pull_request.head.repo.full_name == github.repository && '
                 'github.event.pull_request.head.repo.fork == false && '
                 "github.event.pull_request.user.type != 'Bot' && "
                 "contains(github.event.pull_request.labels.*.name, format('audit-go:{0}', github.event.pull_request.head.sha))")
        template = (
            'on: pull_request\npermissions: {{contents: read}}\n'
            'jobs:\n  review:\n    runs-on: ubuntu-24.04\n    timeout-minutes: 10\n'
            '    if: >-\n      {guard}\n'
            '    permissions: {{contents: read, pull-requests: write}}\n'
            '    steps:\n      - run: echo review\n')
        (folder / 'deepseek-pr-review.yml').write_text(template.format(guard=guard), encoding='utf-8')
        self.assertEqual(check_workflows(self.root), [])
        (folder / 'deepseek-pr-review.yml').write_text(
            template.format(guard=guard).replace('  review:\n', '  other:\n'), encoding='utf-8')

        errors = check_workflows(self.root)

        self.assertTrue(any('PR job must not have write permissions' in error for error in errors),
                        errors)

    def write_required_ci_contract(self):
        workflows = self.root / '.github/workflows'
        workflows.mkdir(parents=True, exist_ok=True)
        web = self.root / 'apps/web'
        web.mkdir(parents=True, exist_ok=True)
        (workflows / 'ci.yml').write_text(
            'on: pull_request\npermissions: {contents: read}\njobs:\n'
            '  python:\n    runs-on: ubuntu-24.04\n    timeout-minutes: 5\n    steps:\n'
            '      - run: python -m ruff check apps\n'
            '      - run: python -m mypy --config-file pyproject.toml\n'
            '      - run: python -m pytest -q tests/unit\n'
            '  web:\n    runs-on: ubuntu-24.04\n    timeout-minutes: 5\n    steps:\n'
            '      - run: npm run lint --prefix apps/web\n'
            '      - run: npm run typecheck --prefix apps/web\n'
            '      - run: npm test --prefix apps/web\n'
            '      - run: npm run build --prefix apps/web\n',
            encoding='utf-8')
        (workflows / 'connected-acceptance.yml').write_text(
            'on: workflow_call\npermissions: {contents: read}\njobs:\n'
            '  mock:\n    runs-on: ubuntu-24.04\n    timeout-minutes: 5\n'
            '    env: {MJOBS_OPERATION_MODE: FIXTURE, MJOBS_COMPOSE_MOCK: "1"}\n'
            '    steps:\n      - run: python -m cli.mock_e2e\n', encoding='utf-8')
        (web / 'package.json').write_text(
            '{"scripts":{"lint":"node scripts/lint.mjs","typecheck":"tsc --noEmit",'
            '"test":"vitest run","build":"npm run typecheck && vite build"}}', encoding='utf-8')

    def test_required_ci_contract_accepts_all_eight_offline_boundaries(self):
        self.write_required_ci_contract()
        self.assertEqual(check_required_ci(self.root), [])

    def test_required_ci_contract_accepts_pytest_xdist_workers(self):
        self.write_required_ci_contract()
        path = self.root / '.github/workflows/ci.yml'
        path.write_text(path.read_text(encoding='utf-8').replace(
            'python -m pytest -q tests/unit\n',
            'python -m pytest -q tests/unit -n 6 --junitxml=outputs/ci/unit.xml\n'),
            encoding='utf-8')
        self.assertEqual(check_required_ci(self.root), [])
        path.write_text(path.read_text(encoding='utf-8').replace('-n 6', '-n'),
                        encoding='utf-8')
        self.assertTrue(any('backend tests' in error for error in check_required_ci(self.root)))

    def test_required_ci_contract_rejects_split_mock_and_fixture_jobs(self):
        self.write_required_ci_contract()
        path = self.root / '.github/workflows/connected-acceptance.yml'
        path.write_text(
            'on: workflow_call\npermissions: {contents: read}\njobs:\n'
            '  mock:\n    runs-on: ubuntu-24.04\n    timeout-minutes: 5\n'
            '    steps:\n      - run: python -m cli.mock_e2e\n'
            '  fixture-decoy:\n    runs-on: ubuntu-24.04\n    timeout-minutes: 5\n'
            '    env: {MJOBS_OPERATION_MODE: FIXTURE, MJOBS_COMPOSE_MOCK: "1"}\n'
            '    steps:\n      - run: echo no-op\n', encoding='utf-8')

        errors = check_required_ci(self.root)

        self.assertTrue(any('mock E2E must run in FIXTURE mode' in error
                            for error in errors), errors)

    def test_required_ci_contract_rejects_each_missing_boundary(self):
        cases = (
            ('backend lint', 'ci.yml', 'python -m ruff check apps'),
            ('backend type check', 'ci.yml', 'python -m mypy --config-file pyproject.toml'),
            ('backend tests', 'ci.yml', 'python -m pytest -q tests/unit'),
            ('frontend lint', 'ci.yml', 'npm run lint --prefix apps/web'),
            ('frontend type check', 'ci.yml', 'npm run typecheck --prefix apps/web'),
            ('frontend tests', 'ci.yml', 'npm test --prefix apps/web'),
            ('frontend build', 'ci.yml', 'npm run build --prefix apps/web'),
            ('mock E2E', 'connected-acceptance.yml', 'python -m cli.mock_e2e'),
        )
        for boundary, workflow, marker in cases:
            with self.subTest(boundary=boundary):
                self.write_required_ci_contract()
                path = self.root / '.github/workflows' / workflow
                path.write_text(path.read_text('utf-8').replace(marker, 'echo omitted'),
                                encoding='utf-8')
                errors = check_required_ci(self.root)
                self.assertTrue(any(boundary in error for error in errors), errors)

    def test_required_ci_contract_rejects_missing_pull_request_trigger(self):
        for workflow, original, replacement, expected in (
                ('ci.yml', 'on: pull_request', 'on: workflow_dispatch', 'pull_request'),
                ('connected-acceptance.yml', 'on: workflow_call',
                 'on: workflow_dispatch', 'workflow_call')):
            with self.subTest(workflow=workflow):
                self.write_required_ci_contract()
                path = self.root / '.github/workflows' / workflow
                path.write_text(path.read_text('utf-8').replace(
                    original, replacement), encoding='utf-8')
                errors = check_required_ci(self.root)
                self.assertTrue(any(workflow in error and expected in error
                                    for error in errors), errors)

    def test_required_ci_contract_rejects_echo_and_comment_decoys(self):
        marker = 'npm run build --prefix apps/web'
        original = f'      - run: {marker}\n'
        decoys = {
            'echo': f'      - run: echo "{marker}"\n',
            'comment': ('      - run: |\n'
                        f'          # {marker}\n'
                        '          echo omitted\n'),
        }
        for kind, replacement in decoys.items():
            with self.subTest(kind=kind):
                self.write_required_ci_contract()
                path = self.root / '.github/workflows/ci.yml'
                path.write_text(path.read_text('utf-8').replace(original, replacement),
                                encoding='utf-8')
                errors = check_required_ci(self.root)
                self.assertTrue(any('frontend build' in error for error in errors), errors)

    def test_required_ci_contract_rejects_non_gating_commands(self):
        marker = 'python -m pytest -q tests/unit'
        original = f'      - run: {marker}\n'
        decoys = {
            'or_true': f'      - run: {marker} || true\n',
            'pipeline': f'      - run: {marker} | cat\n',
            'background': f'      - run: {marker} &\n',
            'semicolon_true': f'      - run: {marker}; true\n',
            'continued_or_true': ('      - run: |\n'
                                  f'          {marker} \\\n'
                                  '            || true\n'),
            'early_exit': ('      - run: |\n'
                           '          exit 0\n'
                           f'          {marker}\n'),
            'assignment_early_exit': ('      - run: |\n'
                                      '          CI=1 exit 0\n'
                                      f'          {marker}\n'),
            'command_early_exit': ('      - run: |\n'
                                   '          command exit 0\n'
                                   f'          {marker}\n'),
            'stateful_expansion_early_exit': ('      - run: |\n'
                                              '          x=exit\n'
                                              '          $x 0\n'
                                              f'          {marker}\n'),
        }
        for kind, replacement in decoys.items():
            with self.subTest(kind=kind):
                self.write_required_ci_contract()
                path = self.root / '.github/workflows/ci.yml'
                path.write_text(path.read_text('utf-8').replace(original, replacement),
                                encoding='utf-8')
                errors = check_required_ci(self.root)
                self.assertTrue(any('backend tests' in error for error in errors), errors)

    def test_required_ci_contract_rejects_skipped_or_non_gating_workflow_paths(self):
        marker = 'python -m pytest -q tests/unit'
        step = f'      - run: {marker}\n'
        cases = {
            'skipped_step': (
                step,
                '      - if: ${{ false }}\n'
                f'        run: {marker}\n',
            ),
            'continue_on_error_step': (
                step,
                f'      - run: {marker}\n'
                '        continue-on-error: true\n',
            ),
            'custom_shell_step': (
                step,
                '      - shell: echo {0}\n'
                f'        run: {marker}\n',
            ),
            'disabled_job': (
                '  python:\n',
                '  python:\n    if: ${{ false }}\n',
            ),
            'continue_on_error_job': (
                '  python:\n',
                '  python:\n    continue-on-error: true\n',
            ),
        }
        for kind, (original, decoy) in cases.items():
            with self.subTest(kind=kind):
                self.write_required_ci_contract()
                path = self.root / '.github/workflows/ci.yml'
                path.write_text(path.read_text('utf-8').replace(original, decoy, 1),
                                encoding='utf-8')
                errors = check_required_ci(self.root)
                self.assertTrue(any('backend tests' in error for error in errors), errors)

    def test_required_ci_contract_rejects_package_script_decoys(self):
        cases = (
            ('frontend lint', '"lint":"node scripts/lint.mjs"',
             '"lint":"echo node scripts/lint.mjs"'),
            ('frontend lint', '"lint":"node scripts/lint.mjs"',
             '"lint":"echo ok # node scripts/lint.mjs"'),
            ('frontend build', '"build":"npm run typecheck && vite build"',
             '"build":"npm run typecheck && echo vite build"'),
            ('frontend build', '"build":"npm run typecheck && vite build"',
             '"build":"npm run typecheck && exit 0 && vite build"'),
            ('frontend build', '"build":"npm run typecheck && vite build"',
             '"build":"npm run typecheck && CI=1 exit 0 && vite build"'),
            ('frontend build', '"build":"npm run typecheck && vite build"',
             '"build":"npm run typecheck && x=exit && $x 0 && vite build"'),
            ('frontend type check', '"typecheck":"tsc --noEmit"',
             '"typecheck":"tsc --noEmit || true"'),
        )
        for boundary, original, decoy in cases:
            with self.subTest(boundary=boundary, decoy=decoy):
                self.write_required_ci_contract()
                path = self.root / 'apps/web/package.json'
                path.write_text(path.read_text('utf-8').replace(original, decoy),
                                encoding='utf-8')
                errors = check_required_ci(self.root)
                self.assertTrue(any(boundary in error for error in errors), errors)

    def test_required_ci_contract_rejects_non_executing_tool_modes(self):
        cases = (
            ('backend lint', '.github/workflows/ci.yml',
             'python -m ruff check apps',
             'python -m ruff check apps --help'),
            ('backend tests', '.github/workflows/ci.yml',
             'python -m pytest -q tests/unit',
             'python -m pytest --collect-only -q tests/unit'),
            ('backend tests', '.github/workflows/ci.yml',
             'python -m pytest -q tests/unit',
             'python -m pytest --version -q tests/unit'),
            ('backend tests', '.github/workflows/ci.yml',
             'python -m pytest -q tests/unit',
             'python -m pytest --co -q tests/unit'),
            ('backend lint', '.github/workflows/ci.yml',
             'python -m ruff check apps',
             'python -m ruff check apps --show-files'),
            ('frontend build', 'apps/web/package.json',
             'npm run typecheck && vite build',
             'npm run typecheck && vite build --help'),
            ('frontend build', 'apps/web/package.json',
             'npm run typecheck && vite build',
             'npm run typecheck && vite build --dry-run'),
            ('frontend type check', 'apps/web/package.json',
             'tsc --noEmit',
             'tsc --noEmit --showConfig'),
        )
        for boundary, relative_path, original, decoy in cases:
            with self.subTest(boundary=boundary):
                self.write_required_ci_contract()
                path = self.root / relative_path
                path.write_text(path.read_text('utf-8').replace(original, decoy),
                                encoding='utf-8')
                errors = check_required_ci(self.root)
                self.assertTrue(any(boundary in error for error in errors), errors)


if __name__ == '__main__':
    unittest.main()
