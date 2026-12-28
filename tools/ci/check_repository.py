"""Read-only public workflow and curated-documentation checks."""
from __future__ import annotations
import argparse
import hashlib
import json
from pathlib import Path
import re
import shlex
import subprocess
from urllib.parse import unquote, urlsplit
import yaml

ROOT = Path(__file__).resolve().parents[2]
DOCS = ['README.md', 'AGENTS.md', 'CODEX_START.md', 'CONTRIBUTING.md', 'SECURITY.md',
        'docs/INSTALLATION.md', 'docs/DEVELOPMENT.md', 'docs/ARCHITECTURE.md',
        'docs/REPO_MAP.md', 'docs/ADDING_JOB_SOURCE.md',
        'docs/ADDING_COMPANY_SOURCE.md', 'docs/ADDING_APPLICATION_ADAPTER.md',
        'docs/DATABASE.md', 'docs/TROUBLESHOOTING.md',
        'docs/maintainers/AUTOMATION.md', 'docs/maintainers/RELEASES.md',
        'docs/maintainers/PUBLIC_REPOSITORY_MODERNIZATION.md']
PIN = re.compile(r'^[\w.-]+/[\w./-]+@[a-f0-9]{40}$')
LINK = re.compile(r'!?\[[^\]\n]*\]\(([^)\n]+)\)')

# Only these complete reviewed manual workflows may use their dedicated runner groups.
# An edit to any of these workflows needs a fresh review and a replacement of its pin.
PUBLIC_HOSTED_RUNNERS = frozenset({'ubuntu-24.04', 'windows-latest'})
# Owner decisions 2026-12-23: only these jobs may run on the org's local runners, never for a fork
# pull request. The changes job reports whether the runner host is available and, for an integration
# merge group, that its queue entry binds this run's merge commit to a fork-free commit range on
# main and that no older active merge-group run still holds a live merge queue entry after routing
# shards to a local runner; without that the job is GitHub-hosted. At most two integration shards
# per merge group take the large local pool, and at most one live local wave runs at a time, so
# queues stay inside the merge-queue timeout. See docs/runbooks/LOCAL_RUNNERS.md.
ROUTED_RUNS_ON = (
    "${{ github.event_name == 'pull_request' && github.event.pull_request.head.repo.full_name == github.repository && "
    "needs.changes.outputs.local == 'true' && "
    """fromJSON('["self-hosted","linux","x64","mtl-local"]') || 'ubuntu-24.04' }}""")
# Manual dispatch is local only for main's own workflow file; template proof runs stay hosted.
ROUTED_DOCKER_RUNS_ON = (
    "${{ (github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main' "
    "&& github.workflow_ref == format('{0}/.github/workflows/integration.yml@refs/heads/main', github.repository) "
    "&& !inputs.postgres_template "
    "|| github.event_name == 'merge_group' && (matrix.shard == 0 || matrix.shard == 1)) "
    "&& needs.changes.outputs.local == 'true' && "
    """fromJSON('["self-hosted","linux","x64","mtl-local-large"]') || 'ubuntu-24.04' }}""")
ROUTED_JOBS = {**{('ci.yml', job): ROUTED_RUNS_ON for job in ('python', 'web', 'repository')},
               ('integration.yml', 'shard'): ROUTED_DOCKER_RUNS_ON}
CALLED_WORKFLOW_FILES = frozenset({
    'integration.yml', 'connected-acceptance.yml', 'dependency-review.yml', 'secret-scan.yml'})
CALL_JOBS = {
    'integration': {
        'workflow': 'integration.yml',
        'kind': 'heavy',
        'permissions': {'actions': 'read', 'contents': 'read', 'pull-requests': 'read'},
    },
    'connected_acceptance': {
        'workflow': 'connected-acceptance.yml',
        'kind': 'heavy',
        'permissions': {'contents': 'read'},
    },
    'dependency_review': {
        'workflow': 'dependency-review.yml',
        'kind': 'light',
        'permissions': {'contents': 'read'},
    },
    'secret_scan': {
        'workflow': 'secret-scan.yml',
        'kind': 'light',
        'permissions': {'contents': 'read'},
    },
}
CALLED_WORKFLOW_TRIGGERS = {
    'integration.yml': {'workflow_call', 'schedule', 'workflow_dispatch'},
    'connected-acceptance.yml': {'workflow_call', 'schedule', 'workflow_dispatch'},
    'dependency-review.yml': {'workflow_call'},
    'secret-scan.yml': {'workflow_call', 'push', 'schedule', 'workflow_dispatch'},
}
CALLED_WORKFLOW_CONCURRENCY = {
    'integration.yml': {
        'group': "integration-${{ github.event.pull_request.number || github.ref }}-${{ github.event_name != 'pull_request' && github.run_id || 'pr' }}",
        'cancel-in-progress': "${{ github.event_name == 'pull_request' }}",
    },
    'connected-acceptance.yml': {
        'group': "synthetic-acceptance-${{ github.event.pull_request.number || github.ref }}-${{ github.event_name != 'pull_request' && github.run_id || 'pr' }}",
        'cancel-in-progress': "${{ github.event_name == 'pull_request' }}",
    },
    'dependency-review.yml': {
        'group': "dependencies-${{ github.event.pull_request.number || github.ref }}-${{ github.event_name != 'pull_request' && github.run_id || 'pr' }}",
        'cancel-in-progress': "${{ github.event_name == 'pull_request' }}",
    },
    'secret-scan.yml': {
        'group': "secrets-${{ github.event.pull_request.number || github.ref }}-${{ github.event_name != 'pull_request' && github.run_id || 'pr' }}",
        'cancel-in-progress': "${{ github.event_name == 'pull_request' }}",
    },
}
HEAVY_CALL_CONDITION = "github.event_name == 'merge_group'"
LIGHT_CALL_CONDITION = (
    "(github.event_name == 'merge_group') || "
    "(github.event_name == 'pull_request' && github.event.pull_request.draft == false)")
LOCAL_RUNNER_WORKFLOW_HASHES = {
    'b1-local-shard-qualification.yml': '8afadf69da3ba2edbcbe196a90ab499c75adec58f2ced40aa391825f24215bf4',
    'local-runner-pilot.yml': '2b34acddbf9cf367830de5d99bc1ceab94a146810bd20f5ced1008e9381216dd',
    'local-runner-benchmark.yml': '5fff8b2c7c18edc79af094b501de1f3b2a1ee08ac02a76dfb4d6a3c689bd8ef3',
    'local-runner-main-integration.yml': '72617a2aa1b3c7d4a92388d5cd7ff32592953544b56b0a93f2e3f8ba6cbb682b',
}



def check_markdown(root: Path, paths: list[str]) -> list[str]:
    errors = []
    for name in paths:
        path = root / name
        if not path.is_file():
            errors.append(f'Missing documented entry point: {name}')
            continue
        text = re.sub(r'```.*?```', '', path.read_text('utf-8'), flags=re.S)
        for value in LINK.findall(text):
            value = value.split(' "', 1)[0].strip('<> ')
            parts = urlsplit(value)
            if parts.scheme or parts.netloc or not parts.path:
                continue
            target = (path.parent / unquote(parts.path)).resolve()
            if not target.is_relative_to(root.resolve()) or not target.exists():
                errors.append(f'{name}: missing local link {value}')
    return errors


# The one reviewed exception to "PR jobs have no write permission": the automatic DeepSeek
# first-pass review may only write PR comments, and only for same-repository PRs.
COMMENT_ONLY_PR_JOB = ('deepseek-pr-review.yml', 'review')
AUDIT_GO = "contains(github.event.pull_request.labels.*.name, format('audit-go:{0}', github.event.pull_request.head.sha))"
FORK_GUARD = (
    'github.event.pull_request.head.repo.full_name == github.repository && '
    'github.event.pull_request.head.repo.fork == false && '
    "github.event.pull_request.user.type != 'Bot' && " + AUDIT_GO)


def _comment_only_review_errors(file_name: str, job_name: str, job: dict, writes: set) -> list[str]:
    where = f'{file_name}/{job_name}'
    errors = []
    if writes != {'pull-requests'}:
        errors.append(f'{where}: comment-only review may write only pull-requests')
    if ' '.join(str(job.get('if', '')).split()) != FORK_GUARD:
        errors.append(f'{where}: comment-only review requires exactly the same-repository fork guard')
    return errors


def _normalize_expression(value: object) -> str:
    return ' '.join(str(value or '').split())


def _trigger_names(doc: object) -> set[str]:
    if not isinstance(doc, dict):
        return set()
    configured = doc.get('on')
    if isinstance(configured, str):
        return {configured}
    if isinstance(configured, dict):
        return set(configured)
    if isinstance(configured, list):
        return {str(item) for item in configured}
    return set()


def _workflow_call_target_errors(root: Path, file_name: str, job_name: str, uses: object) -> list[str]:
    where = f'{file_name}/{job_name}'
    if not isinstance(uses, str) or not re.fullmatch(r'\./\.github/workflows/[\w.-]+\.ya?ml', uses):
        return [f'{where}: reusable workflow call must target a local workflow file']
    target = root / uses[2:]
    if not target.is_file():
        return [f'{where}: reusable workflow call target does not exist: {uses}']
    try:
        called = yaml.load(target.read_text('utf-8'), Loader=yaml.BaseLoader)
    except (OSError, yaml.YAMLError):
        return [f'{where}: reusable workflow call target is unreadable: {uses}']
    if 'workflow_call' not in _trigger_names(called):
        return [f'{where}: reusable workflow call target does not declare workflow_call']
    return []


def check_workflows(root: Path) -> list[str]:
    errors = []
    workflow_dir = root / '.github/workflows'
    for path in sorted((*workflow_dir.glob('*.yml'), *workflow_dir.glob('*.yaml'))):
        source = path.read_text('utf-8')
        reviewed_hash = LOCAL_RUNNER_WORKFLOW_HASHES.get(path.name)
        local_runner_workflow = path.name in LOCAL_RUNNER_WORKFLOW_HASHES
        exact_local_runner = reviewed_hash == hashlib.sha256(source.encode('utf-8')).hexdigest()
        if reviewed_hash and not exact_local_runner:
            errors.append(f'{path.name}: local runner workflow differs from the reviewed workflow')
        doc = yaml.load(source, Loader=yaml.BaseLoader)
        if not isinstance(doc, dict):
            errors.append(f'{path.name}: invalid YAML')
            continue
        triggers = doc.get('on', {})
        if not isinstance(triggers, (str, list, dict)):
            errors.append(f'{path.name}: missing triggers')
            continue
        names = {triggers} if isinstance(triggers, str) else set(triggers)
        if 'pull_request_target' in names:
            errors.append(f'{path.name}: privileged PR event is forbidden')
        if local_runner_workflow:
            if names != {'workflow_dispatch'}:
                errors.append(f'{path.name}: local runner workflow may only trigger on workflow_dispatch')
            if doc.get('permissions') != {}:
                errors.append(f'{path.name}: local runner workflow must use empty token permissions')
            if re.search(r'\bsecrets\.', source):
                errors.append(f'{path.name}: local runner workflow must not reference secrets')
        pull_request = triggers.get('pull_request') if isinstance(triggers, dict) else None
        pull_request_types = pull_request.get('types', []) if isinstance(pull_request, dict) else []
        concurrency = doc.get('concurrency', {})
        if ('ready_for_review' in pull_request_types and isinstance(concurrency, dict)
                and str(concurrency.get('cancel-in-progress', '')).lower() == 'true'):
            errors.append(
                f'{path.name}: ready_for_review must not cancel an in-progress PR validation run')
        if (not local_runner_workflow and doc.get('permissions') != {'contents': 'read'}
                and not exact_local_runner):
            errors.append(f'{path.name}: default token permissions must be contents: read')
        pr_reachable = 'pull_request' in names or path.name == 'ci.yml' or path.name in CALLED_WORKFLOW_FILES
        if path.name == 'ci.yml' or path.name in CALLED_WORKFLOW_FILES:
            if re.search(r'\$\{\{\s*secrets\.', source):
                errors.append(f'{path.name}: gating workflows must not reference secrets')
        for name, job in doc.get('jobs', {}).items():
            if not isinstance(job, dict):
                errors.append(f'{path.name}/{name}: job must be a mapping')
                continue
            if 'uses' in job:
                errors.extend(_workflow_call_target_errors(root, path.name, name, job.get('uses')))
                if 'runs-on' in job or 'steps' in job:
                    errors.append(f'{path.name}/{name}: reusable workflow call job must not define runs-on or steps')
                if 'secrets' in job:
                    errors.append(f'{path.name}/{name}: reusable workflow call job must not pass secrets')
                writes = {k for k, v in job.get('permissions', {}).items() if v == 'write'}
                if writes:
                    errors.append(f'{path.name}/{name}: PR job must not have write permissions')
                continue
            runner = job.get('runs-on')
            routed = (path.name, name) in ROUTED_JOBS and runner == ROUTED_JOBS[(path.name, name)]
            if not exact_local_runner and not routed and (
                    not isinstance(runner, str) or runner not in PUBLIC_HOSTED_RUNNERS):
                errors.append(f'{path.name}/{name}: public CI must not use a personal runner')
            if not str(job.get('timeout-minutes', '')).isdigit():
                errors.append(f'{path.name}/{name}: explicit timeout required')
            writes = {k for k, v in job.get('permissions', {}).items() if v == 'write'}
            if pr_reachable and writes:
                if (path.name, name) == COMMENT_ONLY_PR_JOB:
                    errors.extend(_comment_only_review_errors(path.name, name, job, writes))
                else:
                    errors.append(f'{path.name}/{name}: PR job must not have write permissions')
            for service in job.get('services', {}).values():
                if "--health-cmd '" in service.get('options', ''):
                    errors.append(f'{path.name}/{name}: service health commands require runner-compatible double quotes')
            for step in job.get('steps', []):
                action = step.get('uses')
                if action and not action.startswith('./') and not PIN.fullmatch(action):
                    errors.append(f'{path.name}/{name}: action is not SHA-pinned: {action}')
                if 'workflow_run' in names:
                    if action and action.startswith('actions/download-artifact@'):
                        errors.append(f'{path.name}/{name}: privileged review must not consume PR artifacts')
                    if action and action.startswith('actions/checkout@') and step.get('with', {}).get('ref') != 'main':
                        errors.append(f'{path.name}/{name}: workflow_run checkout must explicitly use trusted main')
                if action and action.startswith('actions/checkout@'):
                    if step.get('with', {}).get('persist-credentials') != 'false':
                        errors.append(f'{path.name}/{name}: checkout must not persist credentials')
    return errors


def _unconditional_failure_gate(item: object) -> bool:
    return (isinstance(item, dict) and 'if' not in item
            and item.get('continue-on-error') in (None, False, 'false'))


# Reviewed conditions: PR draft/docs scoping and merge-queue-only heavy workers.
# Heavy integration and connected acceptance never run for pull requests; their
# aggregates require every shard/full-stack result on merge groups and other
# non-PR events.
SCOPE_JOB_CONDITION = "needs.changes.outputs.heavy == 'true'"
FAST_SCOPE_JOB_CONDITION = "(github.event_name != 'pull_request' && github.event_name != 'merge_group') || ((github.event_name == 'pull_request' && github.event.pull_request.draft == false || github.event_name == 'merge_group') && needs.changes.outputs.heavy == 'true')"
WORKER_JOB_CONDITION = "github.event_name != 'pull_request'"
HEAVY_SCOPE_JOB_CONDITION = WORKER_JOB_CONDITION


HEAVY_JOB_IDS = frozenset({'shard', 'full-stack'})


def _enforced_job(job: dict, job_id: str | None = None) -> bool:
    if job.get('continue-on-error') not in (None, False, 'false'):
        return False
    condition = job.get('if')
    if condition is None:
        return True
    needs = job.get('needs')
    needs = [needs] if isinstance(needs, str) else needs
    scoped_needs = isinstance(needs, list) and 'changes' in needs
    return ((condition == SCOPE_JOB_CONDITION and job_id in HEAVY_JOB_IDS and scoped_needs)
            or (condition == HEAVY_SCOPE_JOB_CONDITION and job_id in HEAVY_JOB_IDS and scoped_needs)
            or (condition == FAST_SCOPE_JOB_CONDITION and job_id in {'python', 'web'} and scoped_needs))


def _has_custom_run_shell(item: dict) -> bool:
    defaults = item.get('defaults')
    run_defaults = defaults.get('run') if isinstance(defaults, dict) else None
    return isinstance(run_defaults, dict) and 'shell' in run_defaults


_SHELL_PATH_CONTROL = frozenset({
    'exit', 'return', 'break', 'continue', 'exec',
    'if', 'then', 'elif', 'else', 'fi',
    'for', 'while', 'until', 'do', 'done',
    'case', 'esac', 'select', 'function', '{', '}', '(', ')',
    'set', 'trap', 'source', '.', 'eval',
})
_SHELL_ASSIGNMENT = re.compile(r'[A-Za-z_][A-Za-z0-9_]*=.*\Z')
_SHELL_DISPATCH_PREFIXES = frozenset({'command', 'builtin'})


def _effective_shell_command(tokens: tuple[str, ...]) -> str | None:
    index = 0
    while index < len(tokens) and _SHELL_ASSIGNMENT.fullmatch(tokens[index]):
        index += 1
    if index == len(tokens):
        return ''
    while tokens[index] in _SHELL_DISPATCH_PREFIXES:
        index += 1
        if index == len(tokens):
            return ''
        if tokens[index].startswith('-'):
            return ''
        while index < len(tokens) and _SHELL_ASSIGNMENT.fullmatch(tokens[index]):
            index += 1
        if index == len(tokens):
            return ''
    command = tokens[index]
    if '$' in command or '`' in command:
        return ''
    return command


def _straight_line_run_commands(script: str) -> tuple[str, ...]:
    commands = []
    for raw_line in script.splitlines():
        command = raw_line.strip()
        if not command or command.startswith('#'):
            continue
        try:
            tokens = shlex.split(command, posix=True)
        except ValueError:
            break
        effective = _effective_shell_command(tuple(tokens))
        if (not tokens or effective in _SHELL_PATH_CONTROL or effective == ''
                or any(operator in command for operator in '|;&')
                or command.rstrip().endswith('\\')):
            break
        commands.append(command)
    return tuple(commands)


def _job_commands(job: dict, job_id: str | None = None) -> tuple[str, ...]:
    if not _enforced_job(job, job_id) or _has_custom_run_shell(job):
        return ()
    commands = []
    for step in job.get('steps', []):
        if (_unconditional_failure_gate(step)
                and 'shell' not in step
                and isinstance(step.get('run'), str)):
            commands.extend(_straight_line_run_commands(step['run']))
    return tuple(commands)


def _workflow_commands(root: Path, name: str) -> tuple[tuple[str, ...], dict]:
    path = root / '.github/workflows' / name
    if not path.is_file():
        return (), {}
    doc = yaml.load(path.read_text('utf-8'), Loader=yaml.BaseLoader)
    if not isinstance(doc, dict):
        return (), {}
    if _has_custom_run_shell(doc):
        return (), doc
    commands = []
    for job_id, job in doc.get('jobs', {}).items():
        if isinstance(job, dict):
            commands.extend(_job_commands(job, job_id))
    return tuple(commands), doc


_BOUNDARY_ARGUMENT_POLICIES = {
    'python -m ruff check': {
        'allow_positionals': True,
    },
    'python -m mypy': {
        'value_options': frozenset({'--config-file'}),
    },
    'python -m pytest': {
        'flags': frozenset({'-q'}),
        'value_options': frozenset({'-n'}),
        'assignment_options': frozenset({'--junitxml='}),
        'allow_positionals': True,
    },
    'python -m cli.mock_e2e': {
        'value_options': frozenset({'--evidence'}),
    },
    'npm run lint --prefix apps/web': {},
    'npm run typecheck --prefix apps/web': {},
    'npm test --prefix apps/web': {},
    'npm run build --prefix apps/web': {},
    'node scripts/lint.mjs': {},
    'tsc --noEmit': {},
    'vitest run': {},
    'vite build': {},
}


def _boundary_arguments_allowed(marker: str, arguments: tuple[str, ...]) -> bool:
    policy = _BOUNDARY_ARGUMENT_POLICIES.get(marker)
    if policy is None:
        return False
    flags = policy.get('flags', frozenset())
    value_options = policy.get('value_options', frozenset())
    assignment_options = policy.get('assignment_options', frozenset())
    allow_positionals = policy.get('allow_positionals', False)
    index = 0
    while index < len(arguments):
        token = arguments[index]
        if token in flags:
            index += 1
        elif token in value_options:
            if index + 1 >= len(arguments) or arguments[index + 1].startswith('-'):
                return False
            index += 2
        elif any(token.startswith(option) and len(token) > len(option)
                 for option in assignment_options):
            index += 1
        elif allow_positionals and not token.startswith('-'):
            index += 1
        else:
            return False
    return True


def _runs_command(commands: tuple[str, ...], marker: str) -> bool:
    marker_tokens = tuple(shlex.split(marker, posix=True))
    for command in commands:
        try:
            command_tokens = tuple(shlex.split(command, posix=True))
        except ValueError:
            continue
        if command_tokens[:len(marker_tokens)] != marker_tokens:
            continue
        options = command_tokens[len(marker_tokens):]
        if (not any(operator in command for operator in '|;&')
                and not command.rstrip().endswith('\\')
                and _boundary_arguments_allowed(marker, options)):
            return True
    return False


def _package_script_commands(script: object) -> tuple[str, ...]:
    if not isinstance(script, str):
        return ()
    lexer = shlex.shlex(script, posix=True, punctuation_chars='|&;')
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return ()
    commands = []
    current = []
    for token in tokens:
        if token == '&&':
            effective = _effective_shell_command(tuple(current))
            if not current or effective in _SHELL_PATH_CONTROL or effective == '':
                return ()
            commands.append(' '.join(current))
            current = []
        elif token and set(token) <= set('|&;'):
            return ()
        else:
            current.append(token)
    effective = _effective_shell_command(tuple(current))
    if not current or effective in _SHELL_PATH_CONTROL or effective == '':
        return ()
    commands.append(' '.join(current))
    return tuple(commands)


def _has_workflow_trigger(doc: dict, trigger: str) -> bool:
    configured = doc.get('on')
    if isinstance(configured, str):
        return configured == trigger
    if isinstance(configured, (list, dict)):
        return trigger in configured
    return False


def check_required_ci(root: Path) -> list[str]:
    """Require every MJ-REQ-278 boundary in offline pull-request CI."""
    errors = []
    fast_commands, fast = _workflow_commands(root, 'ci.yml')
    mock_commands, mock = _workflow_commands(root, 'connected-acceptance.yml')
    for name, doc, trigger in (('ci.yml', fast, 'pull_request'),
                               ('connected-acceptance.yml', mock, 'workflow_call')):
        if not _has_workflow_trigger(doc, trigger):
            errors.append(f'MJ-REQ-278: {name} must run on {trigger}')
    required = {
        'backend lint': (fast_commands, 'python -m ruff check'),
        'backend type check': (fast_commands, 'python -m mypy'),
        'backend tests': (fast_commands, 'python -m pytest'),
        'frontend lint': (fast_commands, 'npm run lint --prefix apps/web'),
        'frontend type check': (fast_commands, 'npm run typecheck --prefix apps/web'),
        'frontend tests': (fast_commands, 'npm test --prefix apps/web'),
        'frontend build': (fast_commands, 'npm run build --prefix apps/web'),
        'mock E2E': (mock_commands, 'python -m cli.mock_e2e'),
    }
    for boundary, (commands, marker) in required.items():
        if not _runs_command(commands, marker):
            errors.append(f'MJ-REQ-278: missing enforced {boundary} boundary ({marker})')

    package_path = root / 'apps/web/package.json'
    try:
        scripts = json.loads(package_path.read_text('utf-8')).get('scripts', {})
    except (OSError, json.JSONDecodeError):
        scripts = {}
    script_markers = {
        'frontend lint': ('lint', 'node scripts/lint.mjs'),
        'frontend type check': ('typecheck', 'tsc --noEmit'),
        'frontend tests': ('test', 'vitest run'),
        'frontend build': ('build', 'vite build'),
    }
    for boundary, (name, marker) in script_markers.items():
        if not _runs_command(_package_script_commands(scripts.get(name)), marker):
            errors.append(f'MJ-REQ-278: web package does not define {boundary} script')

    mock_jobs = mock.get('jobs', {}) if isinstance(mock, dict) else {}
    fixture_mock_jobs = [job for job_id, job in mock_jobs.items() if isinstance(job, dict)
                         and _runs_command(_job_commands(job, job_id), 'python -m cli.mock_e2e')
                         and job.get('env', {}).get('MJOBS_OPERATION_MODE') == 'FIXTURE'
                         and job.get('env', {}).get('MJOBS_COMPOSE_MOCK') == '1']
    if not fixture_mock_jobs:
        errors.append('MJ-REQ-278: mock E2E must run in FIXTURE mode without external job websites')
    return errors


def check_acceptance_dashboard_gate(root: Path) -> list[str]:
    """Keep generated progress validation mandatory, independent of path diffs."""
    path = root / '.github/workflows/ci.yml'
    try:
        doc = yaml.load(path.read_text('utf-8'), Loader=yaml.BaseLoader)
    except (OSError, yaml.YAMLError):
        return ['ci.yml: cannot inspect acceptance dashboard gate']
    jobs = doc.get('jobs', {}) if isinstance(doc, dict) else {}
    python_job = jobs.get('python', {}) if isinstance(jobs, dict) else {}
    steps = python_job.get('steps', []) if isinstance(python_job, dict) else []
    if not isinstance(steps, list):
        return ['ci.yml: Python steps must be a list for acceptance dashboard gate']

    command = 'python -m tools.verification.progress_dashboard --check'
    dashboard_steps = [
        step for step in steps
        if isinstance(step, dict)
        and command in [line.strip() for line in str(step.get('run', '')).splitlines()]
    ]
    if len(dashboard_steps) != 1:
        return ['ci.yml: missing unique progress dashboard freshness command']
    dashboard_step = dashboard_steps[0]
    if dashboard_step.get('if') is not None or ' '.join(str(python_job.get('if', '')).split()) != FAST_SCOPE_JOB_CONDITION:
        return ['ci.yml: progress dashboard freshness check must run for every non-draft heavy PR and every main/queue run']
    if 'changes' not in (python_job.get('needs') if isinstance(python_job.get('needs'), list)
                         else [python_job.get('needs')]):
        return ['ci.yml: Python scope skip requires the exact-head changes job']
    if any(step.get('continue-on-error') not in (None, False, 'false')
           for step in (python_job, dashboard_step)):
        return ['ci.yml: progress dashboard freshness failure must fail CI']
    return []


def check_fast_skip_contract(root: Path) -> list[str]:
    """Keep draft/docs-only skips scoped while the required check always reports."""
    from tools.ci.sibling_gates import REQUIRED_NEEDS

    path = root / '.github/workflows/ci.yml'
    try:
        doc = yaml.load(path.read_text('utf-8'), Loader=yaml.BaseLoader)
    except (OSError, yaml.YAMLError):
        return ['ci.yml: cannot inspect fast skip contract']
    jobs = doc.get('jobs', {}) if isinstance(doc, dict) else {}
    errors = []
    for name in ('python', 'web'):
        job = jobs.get(name, {})
        if ' '.join(str(job.get('if', '')).split()) != FAST_SCOPE_JOB_CONDITION:
            errors.append(f'ci.yml: {name} may skip only draft or docs-only PR work')
        needs = job.get('needs') if isinstance(job.get('needs'), list) else [job.get('needs')]
        if 'changes' not in needs:
            errors.append(f'ci.yml: {name} skip must depend on the exact-head changes job')
    required = jobs.get('required', {})
    expected_needs = set(REQUIRED_NEEDS)
    needs_raw = required.get('needs') if isinstance(required, dict) else None
    needs = set(needs_raw) if isinstance(needs_raw, list) else {needs_raw}
    if required.get('if') != 'always()' or needs != expected_needs:
        errors.append('ci.yml: CI / required must always aggregate the exact fast and sibling job inventory')
    if required.get('permissions') != {'contents': 'read'}:
        errors.append('ci.yml: CI / required must use only contents: read for result evaluation')
    required_env = required.get('env') if isinstance(required, dict) else None
    if not isinstance(required_env, dict):
        errors.append('ci.yml: CI / required must declare its evaluation environment')
        required_env = {}
    if _normalize_expression(required_env.get('RESULTS')) != '${{ toJSON(needs) }}':
        errors.append('ci.yml: CI / required must evaluate the exact needs results')
    for key in ('EVENT_NAME', 'IS_DRAFT', 'HEAVY', 'DEFER_HEAVY'):
        if key not in required_env:
            errors.append(f'ci.yml: CI / required evaluation environment is missing {key}')
    required_steps = required.get('steps', []) if isinstance(required, dict) else []
    required_script = '\n'.join(str(step.get('run', '')) for step in required_steps
                                 if isinstance(step, dict))
    if 'python -m tools.ci.sibling_gates' not in required_script:
        errors.append('ci.yml: required skip acceptance must use the tested sibling result evaluator')
    if any(token in required_script for token in ('--timeout-seconds', '--sha ', 'tools.deploy.wait_for_checks')):
        errors.append('ci.yml: required gate must not poll sibling checks from a runner')
    checkout_index = next((index for index, step in enumerate(required_steps)
                           if isinstance(step, dict)
                           and str(step.get('uses', '')).startswith('actions/checkout@')), None)
    import_index = next((index for index, step in enumerate(required_steps)
                         if isinstance(step, dict)
                         and 'tools.ci.sibling_gates' in str(step.get('run', ''))), None)
    if checkout_index is None or import_index is None or checkout_index >= import_index:
        errors.append('ci.yml: required gate must checkout source before importing repository modules')
    evaluator = root / 'tools/ci/sibling_gates.py'
    try:
        evaluator_source = evaluator.read_text('utf-8')
    except OSError:
        errors.append('tools/ci/sibling_gates.py: required gate evaluator source is missing')
    else:
        for token in ('fast_gate_skip_allowed', 'sibling_skip_allowed'):
            if token not in evaluator_source:
                errors.append(f'tools/ci/sibling_gates.py: required evaluator must use {token}')
    return errors


def check_private_paths(root: Path) -> list[str]:
    result = subprocess.run(['git', '-C', str(root), 'ls-files', '-z'], capture_output=True, check=True)
    errors = []
    for item in result.stdout.decode('utf-8').split('\0'):
        if not item:
            continue
        path = Path(item)
        if path.name == '.env' or item.startswith(('outputs/', '.worktrees/')) or path.suffix in {'.bundle', '.pfx', '.p12'}:
            errors.append(f'Private/runtime artifact is tracked: {item}')
    return errors


def check_pr_audit_contract(root: Path) -> list[str]:
    """Pin the light-PR / heavy-merge-queue boundary.

    Only the fast CI caller and the comment-only first-pass review may trigger on
    pull_request. Heavy integration, connected acceptance and specialized
    acceptance workflows run from merge_group (plus their non-PR schedules or
    manual dispatches); exact-head audit labels never schedule them on a PR.
    """
    expected_pr = {'ci.yml', 'deepseek-pr-review.yml'}
    heavy_specialized = ('scoring-acceptance.yml', 'ai-task-settings-acceptance.yml',
                         'codespaces.yml', 'fleet-control.yml')
    errors = []
    docs = {p.name: yaml.load(p.read_text('utf-8'), Loader=yaml.BaseLoader)
            for p in (root / '.github/workflows').glob('*.yml')}
    sources = {p.name: p.read_text('utf-8')
               for p in (root / '.github/workflows').glob('*.yml')}
    actual_pr = {name for name, doc in docs.items() if 'pull_request' in _trigger_names(doc)}
    if actual_pr != expected_pr:
        errors.append('PR audit: expected only ci.yml and deepseek-pr-review.yml to trigger on pull_request')
    expected_worker_jobs = {
        'ci.yml': {'changes', 'python', 'web', 'repository', 'integration',
                   'connected_acceptance', 'dependency_review', 'secret_scan', 'required'},
        'integration.yml': {'changes', 'shard', 'required'},
        'connected-acceptance.yml': {'changes', 'full-stack', 'required'},
        'dependency-review.yml': {'review'},
        'secret-scan.yml': {'scan'},
    }
    for filename, expected_jobs in expected_worker_jobs.items():
        actual_jobs = set(docs.get(filename, {}).get('jobs', {}))
        if actual_jobs != expected_jobs:
            errors.append(f'{filename}: gating job inventory changed')
    for name, source in sources.items():
        if name != 'deepseek-pr-review.yml' and 'audit-go' in source:
            errors.append(f'{name}: audit-go labels must not schedule CI or heavy gates')
    for name in expected_pr:
        doc = docs.get(name, {})
        triggers = doc.get('on', {}) if isinstance(doc, dict) else {}
        concurrency = doc.get('concurrency', {})
        if (concurrency.get('cancel-in-progress') != "${{ github.event_name == 'pull_request' }}"
                or 'github.event.pull_request.number' not in concurrency.get('group', '')):
            errors.append(f'{name}: PR audit requires per-PR cancellation')
        if name != 'deepseek-pr-review.yml' and (
                'merge_group' not in _trigger_names(doc) or 'github.run_id' not in concurrency.get('group', '')):
            errors.append(f'{name}: merge groups need full validation and unique non-cancelling groups')
        if name == 'ci.yml':
            types = triggers.get('pull_request', {}).get('types', []) if isinstance(triggers, dict) else []
            if set(types) != {'opened', 'synchronize', 'reopened', 'ready_for_review'}:
                errors.append('ci.yml: pull_request action inventory changed; audit label actions must not trigger CI')
            continue
        types = triggers.get('pull_request', {}).get('types', []) if isinstance(triggers, dict) else []
        if not {'opened', 'synchronize', 'reopened', 'ready_for_review',
                'labeled', 'unlabeled'} <= set(types):
            errors.append(f'{name}: exact-head review action inventory changed')
        job = doc.get('jobs', {}).get('review', {}) if isinstance(doc, dict) else {}
        if _normalize_expression(job.get('if')) != FORK_GUARD:
            errors.append(f'{name}/review: exact-head audit expression changed or missing')
    if set(docs.get('verified-review.yml', {}).get('on', {})) != {'workflow_dispatch'}:
        errors.append('verified-review.yml: documentation comments must be manual, not a fourth pre-GO family')
    for filename in heavy_specialized:
        triggers = _trigger_names(docs.get(filename, {}))
        if 'merge_group' not in triggers:
            errors.append(f'{filename}: heavy acceptance must run on merge_group')
        if 'pull_request' in triggers:
            errors.append(f'{filename}: heavy acceptance must not run on pull_request')
    for filename, expected_triggers in CALLED_WORKFLOW_TRIGGERS.items():
        doc = docs.get(filename, {})
        actual_triggers = _trigger_names(doc)
        if actual_triggers != expected_triggers:
            errors.append(f'{filename}: workflow_call worker trigger inventory changed')
        if 'pull_request' in actual_triggers or 'merge_group' in actual_triggers:
            errors.append(f'{filename}: workflow_call worker must not trigger directly on pull_request or merge_group')
        if isinstance(doc, dict) and doc.get('concurrency') != CALLED_WORKFLOW_CONCURRENCY[filename]:
            errors.append(f'{filename}: concurrency behavior changed for workflow_call worker')
    for filename, heavy_job in (('integration.yml', 'shard'), ('connected-acceptance.yml', 'full-stack')):
        doc = docs.get(filename, {})
        jobs = doc.get('jobs', {}) if isinstance(doc, dict) else {}
        if _normalize_expression(jobs.get('changes', {}).get('if')) != WORKER_JOB_CONDITION:
            errors.append(f'{filename}/changes: heavy worker scope condition changed or missing')
        if _normalize_expression(jobs.get(heavy_job, {}).get('if')) != WORKER_JOB_CONDITION:
            errors.append(f'{filename}/{heavy_job}: heavy worker must not run for pull_request')
        if _normalize_expression(jobs.get('required', {}).get('if')) != 'always()':
            errors.append(f'{filename}/required: aggregate must always report')
    for filename, job_id in (('dependency-review.yml', 'review'), ('secret-scan.yml', 'scan')):
        doc = docs.get(filename, {})
        job = doc.get('jobs', {}).get(job_id, {}) if isinstance(doc, dict) else {}
        expected = "github.event_name != 'pull_request' || github.event.pull_request.draft == false"
        if _normalize_expression(job.get('if')) != expected:
            errors.append(f'{filename}/{job_id}: draft skip expression changed or missing')
    ci_jobs = docs.get('ci.yml', {}).get('jobs', {}) if isinstance(docs.get('ci.yml'), dict) else {}
    for job_id, spec in CALL_JOBS.items():
        job = ci_jobs.get(job_id)
        if not isinstance(job, dict):
            errors.append(f'ci.yml/{job_id}: missing reusable-workflow call job')
            continue
        if job.get('uses') != f'./.github/workflows/{spec["workflow"]}':
            errors.append(f'ci.yml/{job_id}: must call ./.github/workflows/{spec["workflow"]}')
        expected_if = HEAVY_CALL_CONDITION if spec['kind'] == 'heavy' else LIGHT_CALL_CONDITION
        if _normalize_expression(job.get('if')) != expected_if:
            errors.append(f'ci.yml/{job_id}: exact-head call condition changed or missing')
        if job.get('permissions') != spec['permissions']:
            errors.append(f'ci.yml/{job_id}: call permissions must be exactly {spec["permissions"]}')
        if 'secrets' in job:
            errors.append(f'ci.yml/{job_id}: reusable workflow call must not pass secrets')
        if spec['kind'] == 'heavy':
            needs = job.get('needs') if isinstance(job.get('needs'), list) else [job.get('needs')]
            if 'changes' not in needs:
                errors.append(f'ci.yml/{job_id}: heavy call must depend on the exact-head changes job')
    return errors


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, default=ROOT)
    root = parser.parse_args().root.resolve()
    from tools.ownership_index import check_index
    ownership_current, ownership_message = check_index(root)
    errors = (check_markdown(root, DOCS) + check_workflows(root)
              + check_required_ci(root) + check_acceptance_dashboard_gate(root)
              + check_fast_skip_contract(root)
              + check_pr_audit_contract(root)
              + check_private_paths(root)
              + ([] if ownership_current else [ownership_message]))
    for error in errors:
        print(error)
    print(f'Public repository policy: {"FAIL" if errors else "PASS"} ({len(errors)} errors)')
    return int(bool(errors))


if __name__ == '__main__':
    raise SystemExit(main())
