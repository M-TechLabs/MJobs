"""Read-only public workflow and curated-documentation checks."""
from __future__ import annotations
import argparse
import json
from pathlib import Path
import re
import shlex
import subprocess
from typing import Iterable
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
FORK_GUARD = (
    'github.event.pull_request.head.repo.full_name == github.repository && '
    'github.event.pull_request.head.repo.fork == false && '
    "github.event.pull_request.user.type != 'Bot'")

# Local runner policy (public-repository threat model). This is a reviewed
# lint/reviewer aid, not a runtime security control: workflow files in a PR are
# PR-controlled code. GitHub's fork-approval setting (all_external_contributors),
# the process-level review of workflow changes and the operator rule are the real
# boundary (the ruleset currently requires no approving or code-owner review).
#
# Because M-TechLabs/MJobs is a PUBLIC repository, a self-hosted runner label may
# only appear in workflows whose EVERY trigger is merge_group, push to main or
# workflow_dispatch. pull_request, pull_request_target and every other event that
# fork or PR-authored code can reach (including workflow_call from a PR
# workflow) must stay on GitHub-hosted runners.
LOCAL_RUNNER_RUNS_ON = ['self-hosted', 'mjobs-local']
LOCAL_RUNNER_GUARD = (
    "(github.event_name == 'push' && github.ref == 'refs/heads/main') || "
    "(github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main') || "
    "(github.event_name == 'merge_group' && "
    "startsWith(github.ref, 'refs/heads/gh-readonly-queue/main/'))"
)
# Kept ready (dormant) for activation in a separate small PR after explicit
# Dylan registration yes and runners online. While deferred there is no active
# .github/workflows/ci-local-advisory.yml; check_local_runner_template requires
# the .template below to exist and any restored active workflow to match it.
LOCAL_RUNNER_ALLOWLIST = frozenset({
    ('ci-local-advisory.yml', 'local-python'),
    ('ci-local-advisory.yml', 'local-web'),
    ('ci-local-advisory.yml', 'local-repository'),
})
LOCAL_RUNNER_TEMPLATE = 'infra/local-runner/workflows/ci-local-advisory.yml.template'
LOCAL_RUNNER_TEMPLATE_DIR = 'infra/local-runner/workflows'
LOCAL_RUNNER_ACTIVE_WORKFLOW = '.github/workflows/ci-local-advisory.yml'
LOCAL_RUNNER_ALLOWED_TRIGGERS = frozenset({'push', 'merge_group', 'workflow_dispatch'})
LOCAL_RUNNER_BANNED_TRIGGERS = frozenset({
    'pull_request', 'pull_request_target', 'pull_request_review',
    'pull_request_review_comment', 'workflow_run', 'workflow_call',
    'issue_comment', 'issues', 'schedule',
})
LOCAL_RUNNER_PUSH_FILTER = {'branches': ['main']}
SELF_HOSTED_MARKER = re.compile(r'(?i)self-hosted|mjobs-local')
LOCAL_RUNNER_FORBIDDEN_JOB_KEYS = ('container', 'services', 'environment')
# Fixed GitHub-hosted labels only. Lists, mappings, matrix/expressions and
# custom labels are denied by default.
HOSTED_RUNS_ON = frozenset({
    'ubuntu-24.04', 'ubuntu-22.04', 'windows-latest', 'windows-2022',
    'macos-latest', 'macos-14',
})
SECRETS_EXPRESSION = re.compile(r'(?i)(?<![A-Za-z0-9_])secrets(?![A-Za-z0-9_])')


def _iter_strings(value: object) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str):
                yield key
            yield from _iter_strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_strings(item)


def _has_secrets_reference(value: object) -> bool:
    if any(SECRETS_EXPRESSION.search(text) for text in _iter_strings(value)):
        return True
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str) and key.strip().lower() == 'secrets':
                return True
            if _has_secrets_reference(item):
                return True
    elif isinstance(value, (list, tuple)):
        return any(_has_secrets_reference(item) for item in value)
    return False


def _job_permissions_write(job: dict) -> bool:
    permissions = job.get('permissions')
    if permissions is None:
        return False
    if isinstance(permissions, str):
        return permissions.strip().lower() not in {'read-all'}
    if isinstance(permissions, dict):
        return any(
            str(value).strip().lower() not in {'read', 'none'}
            for value in permissions.values()
        )
    return True


def _use_is_cache_action(action: str) -> bool:
    target = action.split('@', 1)[0].strip().lower()
    if target.startswith('actions/cache'):
        return True
    parts = [part for part in target.split('/') if part]
    return len(parts) >= 2 and 'cache' in parts[-1]


def _trigger_names(triggers: object) -> set[str]:
    if isinstance(triggers, str):
        return {triggers}
    if isinstance(triggers, (list, tuple, dict)):
        return {str(item) for item in triggers}
    return set()


def _workflow_run_names(parsed: list[tuple[Path, dict]]) -> set[str]:
    names: set[str] = set()
    for _path, doc in parsed:
        triggers = doc.get('on')
        if not isinstance(triggers, dict):
            continue
        configured = triggers.get('workflow_run')
        if isinstance(configured, dict):
            workflows = configured.get('workflows', [])
            if isinstance(workflows, str):
                names.add(workflows)
            elif isinstance(workflows, (list, tuple)):
                names.update(str(item) for item in workflows)
    return names


def _has_self_hosted_marker(value: object) -> bool:
    return any(SELF_HOSTED_MARKER.search(text) for text in _iter_strings(value))


def _push_filter_errors(where: str, on_value: object, triggers: set[str]) -> list[str]:
    """A local push trigger must be exactly `branches: [main]` (no tags/paths/others)."""
    if 'push' not in triggers:
        return []
    configured = on_value.get('push') if isinstance(on_value, dict) else None
    if configured != LOCAL_RUNNER_PUSH_FILTER:
        return [
            f'{where}: local runner push trigger must be exactly '
            f'{LOCAL_RUNNER_PUSH_FILTER!r} (main branch only, no tags/paths filters)'
        ]
    return []


def _self_hosted_trigger_errors(file_name: str, doc: dict, triggers: set[str]) -> list[str]:
    """Fail any workflow that names a self-hosted label unless all triggers are safe.

    Applies to every workflow (and template), allow-listed or not: a self-hosted
    or mjobs-local label anywhere in jobs is only acceptable when every trigger of
    the file is merge_group, push or workflow_dispatch. This also covers labels
    smuggled through matrix/expressions and reusable (workflow_call) workflows
    that a pull_request workflow could invoke.
    """
    jobs = doc.get('jobs')
    if not isinstance(jobs, dict) or not _has_self_hosted_marker(jobs):
        return []
    unsafe = sorted(triggers - LOCAL_RUNNER_ALLOWED_TRIGGERS)
    if unsafe or not triggers:
        return [
            f'{file_name}: self-hosted runner label is forbidden in a workflow with '
            f'pull_request/fork-reachable trigger(s) {unsafe or ["<none>"]}; only '
            f'{sorted(LOCAL_RUNNER_ALLOWED_TRIGGERS)} may target the self-hosted runner '
            '(public repository: fork and pull_request jobs never run on it)'
        ]
    return []


def _local_job_errors(
    file_name: str,
    job_id: str,
    job: dict,
    triggers: set[str],
    workflow_name: str,
    workflow_run_names: set[str],
    workflow: dict,
) -> list[str]:
    where = f'{file_name}/{job_id}'
    errors: list[str] = []
    if job.get('runs-on') != LOCAL_RUNNER_RUNS_ON:
        errors.append(
            f'{where}: local runner runs-on must equal parsed label list '
            f'{LOCAL_RUNNER_RUNS_ON!r}'
        )
    actual_guard = ' '.join(str(job.get('if', '')).split())
    if actual_guard != LOCAL_RUNNER_GUARD:
        errors.append(
            f'{where}: local runner requires the exact merge_group/main-push/'
            'workflow_dispatch(main) job guard'
        )
    if not triggers or not triggers <= LOCAL_RUNNER_ALLOWED_TRIGGERS:
        errors.append(
            f'{where}: local runner triggers must be limited to '
            f'{sorted(LOCAL_RUNNER_ALLOWED_TRIGGERS)}'
        )
    if triggers & LOCAL_RUNNER_BANNED_TRIGGERS:
        errors.append(
            f'{where}: self-hosted runner is reachable from banned trigger(s) '
            f'{sorted(triggers & LOCAL_RUNNER_BANNED_TRIGGERS)}; fork/PR jobs must '
            'never target the self-hosted runner'
        )
    errors.extend(_push_filter_errors(where, workflow.get('on'), triggers))
    for key in LOCAL_RUNNER_FORBIDDEN_JOB_KEYS:
        if key in job:
            errors.append(f'{where}: local runner job must not define {key}')
    if _job_permissions_write(job):
        errors.append(f'{where}: local runner job must not have write permissions')
    if _has_secrets_reference(job):
        errors.append(f'{where}: local runner job must not reference secrets')
    if _has_secrets_reference(workflow.get('env')):
        errors.append(f'{where}: local runner workflow must not reference secrets in env')
    if workflow.get('permissions') != {'contents': 'read'}:
        errors.append(f'{where}: local runner workflow permissions must be contents: read only')
    if workflow_name == 'CI - fast' or workflow_name in workflow_run_names:
        errors.append(
            f'{where}: local runner workflow name must not match CI - fast or a workflow_run list'
        )
    for step in job.get('steps', []):
        if not isinstance(step, dict):
            continue
        action = str(step.get('uses', '') or '')
        if action and _use_is_cache_action(action):
            errors.append(f'{where}: local runner must not use cache actions ({action})')
        with_values = step.get('with')
        if isinstance(with_values, dict) and 'cache' in with_values and str(with_values['cache']).strip():
            errors.append(f'{where}: local runner must not enable action cache inputs')
    return errors


def _comment_only_review_errors(file_name: str, job_name: str, job: dict, writes: set) -> list[str]:
    where = f'{file_name}/{job_name}'
    errors = []
    if writes != {'pull-requests'}:
        errors.append(f'{where}: comment-only review may write only pull-requests')
    if ' '.join(str(job.get('if', '')).split()) != FORK_GUARD:
        errors.append(f'{where}: comment-only review requires exactly the same-repository fork guard')
    return errors


def check_local_runner_template(root: Path) -> list[str]:
    """Keep the local advisory workflow deferred until explicit activation.

    The .template file must exist outside .github/workflows. After registration
    restores the workflow in a separate small PR, the active copy must match the
    template byte-for-byte (copy/restore), so activation is deliberate and cannot
    drift from the reviewed template. STRICT deny-by-default workflow validation
    for active files remains in check_workflows(); the dormant allow-list entries
    above stay ready.
    """
    template = root / LOCAL_RUNNER_TEMPLATE
    active = root / LOCAL_RUNNER_ACTIVE_WORKFLOW
    errors: list[str] = []
    template_text = None
    if not template.is_file():
        errors.append(
            f'{LOCAL_RUNNER_TEMPLATE}: deferred local-runner workflow template is missing'
        )
    else:
        template_text = template.read_text('utf-8')
    if active.exists() and template_text is not None:
        if active.read_text('utf-8') != template_text:
            errors.append(
                f'{LOCAL_RUNNER_ACTIVE_WORKFLOW}: active local-runner workflow must match '
                f'{LOCAL_RUNNER_TEMPLATE} (copy/restore the template after registration)'
            )
    # Dormant templates are validated with the same self-hosted policy as active
    # workflows, so a template can never be restored into a PR/fork-reachable shape.
    template_dir = root / LOCAL_RUNNER_TEMPLATE_DIR
    if template_dir.is_dir():
        for path in sorted(template_dir.glob('*.template')):
            errors.extend(_template_policy_errors(path))
    return errors


def _template_policy_errors(path: Path) -> list[str]:
    file_name = path.name.removesuffix('.template')
    label = f'{LOCAL_RUNNER_TEMPLATE_DIR}/{path.name}'
    try:
        doc = yaml.load(path.read_text('utf-8'), Loader=yaml.BaseLoader)
    except yaml.YAMLError:
        return [f'{label}: invalid YAML']
    if not isinstance(doc, dict):
        return [f'{label}: invalid YAML']
    on_value = doc.get('on', {})
    triggers = _trigger_names(on_value) if isinstance(on_value, (str, list, dict)) else set()
    errors = [error.replace(file_name, label, 1)
              for error in _self_hosted_trigger_errors(file_name, doc, triggers)]
    for job_id, job in (doc.get('jobs') or {}).items():
        if not isinstance(job, dict) or 'uses' in job:
            continue
        if (file_name, job_id) in LOCAL_RUNNER_ALLOWLIST:
            errors.extend(
                _local_job_errors(label, job_id, job, triggers,
                                  str(doc.get('name') or ''), set(), doc))
        elif _has_self_hosted_marker(job):
            errors.append(
                f'{label}/{job_id}: self-hosted runner label requires an exact '
                '(workflow file, job id) local-runner allow-list entry'
            )
    return errors


def check_workflows(root: Path) -> list[str]:
    errors = []
    parsed: list[tuple[Path, dict]] = []
    workflow_paths = sorted(
        set((root / '.github/workflows').glob('*.yml'))
        | set((root / '.github/workflows').glob('*.yaml'))
    )
    for path in workflow_paths:
        doc = yaml.load(path.read_text('utf-8'), Loader=yaml.BaseLoader)
        if not isinstance(doc, dict):
            errors.append(f'{path.name}: invalid YAML')
            continue
        parsed.append((path, doc))
    workflow_run_names = _workflow_run_names(parsed)
    local_job_ids: set[str] = set()
    for path, doc in parsed:
        triggers = doc.get('on', {})
        if not isinstance(triggers, (str, list, dict)):
            errors.append(f'{path.name}: missing triggers')
            continue
        names = _trigger_names(triggers)
        errors.extend(_self_hosted_trigger_errors(path.name, doc, names))
        if 'pull_request_target' in names:
            errors.append(f'{path.name}: privileged PR event is forbidden')
        pull_request = triggers.get('pull_request') if isinstance(triggers, dict) else None
        pull_request_types = pull_request.get('types', []) if isinstance(pull_request, dict) else []
        concurrency = doc.get('concurrency', {})
        if ('ready_for_review' in pull_request_types and isinstance(concurrency, dict)
                and str(concurrency.get('cancel-in-progress', '')).lower() == 'true'):
            errors.append(
                f'{path.name}: ready_for_review must not cancel an in-progress PR validation run')
        if doc.get('permissions') != {'contents': 'read'}:
            errors.append(f'{path.name}: default token permissions must be contents: read')
        workflow_name = str(doc.get('name') or '')
        workflow_has_local_job = False
        for name, job in doc.get('jobs', {}).items():
            if not isinstance(job, dict):
                errors.append(f'{path.name}/{name}: job must be a mapping')
                continue
            if 'uses' in job:
                uses = str(job.get('uses') or '')
                if not uses.startswith('./'):
                    errors.append(
                        f'{path.name}/{name}: external reusable workflow job-calls are forbidden '
                        '(only local ./ calls are allowed)'
                    )
                continue
            local_allowed = (path.name, name) in LOCAL_RUNNER_ALLOWLIST
            runs_on = job.get('runs-on')
            if local_allowed:
                workflow_has_local_job = True
                local_job_ids.add(name)
                errors.extend(_local_job_errors(
                    path.name, name, job, names, workflow_name,
                    workflow_run_names, doc,
                ))
            elif not (isinstance(runs_on, str) and runs_on in HOSTED_RUNS_ON):
                errors.append(
                    f'{path.name}/{name}: public CI must not use a personal runner; '
                    f'runs-on must be an exact hosted label from {sorted(HOSTED_RUNS_ON)} '
                    'or an allowlisted local-runner job'
                )
            if not str(job.get('timeout-minutes', '')).isdigit():
                errors.append(f'{path.name}/{name}: explicit timeout required')
            job_permissions = job.get('permissions')
            writes = (
                {k for k, v in job_permissions.items() if v == 'write'}
                if isinstance(job_permissions, dict)
                else set()
            )
            if 'pull_request' in names and writes:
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
        if workflow_has_local_job:
            # A local job must be non-required; keep it out of the required
            # aggregator's needs even if a future edit adds another local job.
            required_needs = set()
            ci_path = root / '.github/workflows/ci.yml'
            if ci_path.is_file():
                try:
                    ci_doc = yaml.load(ci_path.read_text('utf-8'), Loader=yaml.BaseLoader)
                    required = (ci_doc.get('jobs') or {}).get('required', {})
                    needs = required.get('needs', []) if isinstance(required, dict) else []
                    if isinstance(needs, str):
                        required_needs = {needs}
                    elif isinstance(needs, (list, tuple)):
                        required_needs = {str(item) for item in needs}
                except yaml.YAMLError:
                    required_needs = set()
            if local_job_ids & required_needs:
                errors.append(
                    f'{path.name}: local runner jobs must not be in ci.yml required needs'
                )
    return errors


def _unconditional_failure_gate(item: object) -> bool:
    return (isinstance(item, dict) and 'if' not in item
            and item.get('continue-on-error') in (None, False, 'false'))


# The only job-level condition that still counts as an enforced boundary: documentation-only
# pull-request/merge-queue scope (tools.ci.changed_scope) skips the heavy job, and a sibling
# always-run aggregate job reports the stable required check name.
SCOPE_JOB_CONDITION = "needs.changes.outputs.heavy == 'true'"


HEAVY_JOB_IDS = frozenset({'shard', 'full-stack'})


def _enforced_job(job: dict, job_id: str | None = None) -> bool:
    if job.get('continue-on-error') not in (None, False, 'false'):
        return False
    condition = job.get('if')
    if condition is None:
        return True
    needs = job.get('needs')
    needs = [needs] if isinstance(needs, str) else needs
    return (condition == SCOPE_JOB_CONDITION and job_id in HEAVY_JOB_IDS
            and isinstance(needs, list) and 'changes' in needs)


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
    for name, doc in (('ci.yml', fast), ('connected-acceptance.yml', mock)):
        if not _has_workflow_trigger(doc, 'pull_request'):
            errors.append(f'MJ-REQ-278: {name} must run on pull_request')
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
    if dashboard_step.get('if') is not None or python_job.get('if') is not None:
        return ['ci.yml: progress dashboard freshness check must be unconditional']
    if any(step.get('continue-on-error') not in (None, False, 'false')
           for step in (python_job, dashboard_step)):
        return ['ci.yml: progress dashboard freshness failure must fail CI']
    return []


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


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, default=ROOT)
    root = parser.parse_args().root.resolve()
    from tools.ownership_index import check_index
    ownership_current, ownership_message = check_index(root)
    errors = (check_markdown(root, DOCS) + check_workflows(root)
              + check_local_runner_template(root)
              + check_required_ci(root) + check_acceptance_dashboard_gate(root)
              + check_private_paths(root)
              + ([] if ownership_current else [ownership_message]))
    for error in errors:
        print(error)
    print(f'Public repository policy: {"FAIL" if errors else "PASS"} ({len(errors)} errors)')
    return int(bool(errors))


if __name__ == '__main__':
    raise SystemExit(main())
