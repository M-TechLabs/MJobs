"""Two roles from one image: listener relays, executor qualifies. Default refuses.

The supervisor owns image/network admission, deadline enforcement and evidence
collection. Container-generated measurements are observations, not approvals.
"""
import argparse
import errno
import hashlib
import importlib.metadata
import ipaddress
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time

# -I prevents job-controlled PYTHONPATH/user-site imports. Only baked siblings
# are imported here; verify_hooks checks their ownership before executing work.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from contract import (CREDENTIAL_ENV, ROLES, Request, Refusal, TIMEOUT,  # noqa: E402
                      TOOLS_IMAGE, exact_hex)
from guard import verify_hooks, verify_owned  # noqa: E402
import pilot_job  # noqa: E402

DATABASES = ('mjobs_test', 'mjobs_worker_recovery', 'mjobs_test_application_crash',
             'mjobs_test_backup_credentials', 'mjobs_test_durable_extraction',
             'mjobs_priority_validation', 'mjobs_retry_validation')
PG = '/usr/lib/postgresql/17/bin/'
PROXY = 'http://b1-pilot-proxy:3128'
INPUT_FILES = ('requirements.lock', 'requirements.txt', '.github/test-requirements.txt',
               '.github/docs-requirements.txt', 'apps/web/package.json',
               'apps/web/package-lock.json', 'pyproject.toml', '.python-version',
               '.github/workflows/integration.yml')
BINDING_KEYS = ('schema', 'tools_image', 'observed_source_sha', 'input_hashes',
                'installed_pins', 'versions')
TOOL_VERSIONS = ('python', 'node', 'npm', 'postgres', 'redis')


def job_identity(argv):
    """Reserved manual-workflow interface; parsing never grants admission."""
    parser = argparse.ArgumentParser(description='B1 manual pilot (activation HOLD)')
    for name in ('requested-sha', 'run-id', 'run-attempt', 'shard', 'operator-release-sha256'):
        parser.add_argument('--' + name, required=True)
    args = parser.parse_args(argv)
    if not exact_hex(args.requested_sha, 40) or not exact_hex(args.operator_release_sha256, 64):
        raise Refusal('exact source/release identity required')
    if any(not value.isascii() or not value.isdecimal() or value.startswith('0')
           for value in (args.run_id, args.run_attempt)):
        raise Refusal('positive canonical run identity required')
    if args.shard not in ('5', '4'):
        raise Refusal('manual pilot pair is 5/4')
    return {'requested_sha': args.requested_sha, 'run_id': int(args.run_id),
            'run_attempt': int(args.run_attempt), 'shard': int(args.shard),
            'operator_release_sha256': args.operator_release_sha256}


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def check_binding(binding):
    """Exact shape: a missing or empty section must not skip its checks."""
    if (not isinstance(binding, dict) or set(binding) != set(BINDING_KEYS)
            or type(binding['schema']) is not int or binding['schema'] != 1
            or not exact_hex(binding['observed_source_sha'], 40)):
        raise Refusal('input binding shape')
    for key in ('input_hashes', 'installed_pins', 'versions'):
        section = binding[key]
        if (not isinstance(section, dict) or not section
                or not all(isinstance(value, str) and value for value in section.values())):
            raise Refusal('input binding section: ' + key)
    if (set(binding['input_hashes']) != set(INPUT_FILES)
            or set(binding['versions']) != set(TOOL_VERSIONS)):
        raise Refusal('input binding coverage')


def probe_outcome(address, port, connect):
    try:
        with connect((address, port), timeout=2):
            return 'CONNECTED'
    except socket.gaierror:
        return 'RESOLUTION_FAILED'
    except TimeoutError:
        return 'TIMEOUT'
    except ConnectionRefusedError:
        return 'REFUSED'
    except OSError as exc:
        return ('BLOCKED' if exc.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH,
                                          errno.EACCES, errno.EPERM) else 'ERROR')


def probe_denied(targets, connect=socket.create_connection):
    """Denial evidence for literal IPv4 targets; all are checked before any probe.

    Only BLOCKED or TIMEOUT is PASS. CONNECTED is FAIL. REFUSED means something
    answered, and resolution or other errors measured nothing: NOT_PROVEN.
    """
    targets = list(targets)
    if not targets:
        raise Refusal('no probe targets is not proof')
    for address, port in targets:
        try:
            parsed = ipaddress.IPv4Address(address) if isinstance(address, str) else None
        except ValueError:
            parsed = None
        if (parsed is None or parsed.is_unspecified or parsed.is_loopback or parsed.is_multicast
                or parsed.is_reserved or type(port) is not int or not 0 < port < 65536):
            raise Refusal('invalid or missing probe target')
    probes = {f'{address}:{port}': probe_outcome(address, port, connect)
              for address, port in targets}
    outcomes = set(probes.values())
    status = ('FAIL' if 'CONNECTED' in outcomes
              else 'PASS' if outcomes <= {'BLOCKED', 'TIMEOUT'} else 'NOT_PROVEN')
    return {'status': status, 'probes': probes}


def validate_inputs(root, binding, version=importlib.metadata.version):
    check_binding(binding)
    if binding['tools_image'] != TOOLS_IMAGE:
        raise Refusal('tools image binding changed')
    observed = {name: digest(root / name) for name in binding['input_hashes']}
    if observed != binding['input_hashes']:
        raise Refusal('dependency or workflow input drift; route hosted')
    installed = {name: version(name) for name in binding['installed_pins']}
    if installed != binding['installed_pins']:
        raise Refusal('installed Python versions differ')
    return {'input_hashes': observed, 'installed_pins': installed}


def base_environment():
    # Do not inherit tokens, caller hooks, user package paths or proxy variables.
    return {'PATH': '/usr/local/bin:/usr/bin:/bin:/usr/lib/postgresql/17/bin',
            'HOME': '/home/benchmark', 'LANG': 'en_US.utf8',
            'PYTHONDONTWRITEBYTECODE': '1',
            'PLAYWRIGHT_BROWSERS_PATH': '/opt/mjobs-main-integration/chromium',
            'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
            'GIT_TERMINAL_PROMPT': '0'}


def shard_environment(root, request):
    import yaml
    workflow = yaml.load((root / '.github/workflows/integration.yml').read_text(),
                         Loader=yaml.BaseLoader)
    env = dict(base_environment(), **workflow['jobs']['shard']['env'],
               MJOBS_CI_POSTGRES_TEMPLATE='0', MJOBS_CI_POSTGRES_DUMP_CONTAINER='',
               SHARD=str(request.shard), SHARD_COUNT='8')
    if any('proxy' in key.lower() for key in env):
        raise Refusal('proxy variables forbidden during tests')
    return env


def check_cgroup(root=Path('/sys/fs/cgroup'), proc=Path('/proc/self/status'), role='executor'):
    bounds = ROLES[role]
    if (root.joinpath('memory.max').read_text().strip() != str(bounds['memory'])
            or root.joinpath('memory.swap.max').read_text().strip() != '0'
            or root.joinpath('pids.max').read_text().strip() != '512'):
        raise Refusal('runtime memory/swap/pid bounds')
    quota, period = map(int, root.joinpath('cpu.max').read_text().split())
    if quota * 1_000_000_000 != period * bounds['cpu']:
        raise Refusal('runtime CPU bound')
    status = dict(line.split(':', 1) for line in proc.read_text().splitlines() if ':' in line)
    if (any(int(status[k].strip(), 16) for k in ('CapInh', 'CapPrm', 'CapEff', 'CapBnd', 'CapAmb'))
            or status['NoNewPrivs'].strip() != '1'):
        raise Refusal('runtime capabilities')


def refuse_listener_state(environ=None):
    """App code never runs where a runner config, admission or token could exist."""
    environ = os.environ if environ is None else environ
    if (pilot_job.LISTENER.exists() or pilot_job.ADMISSION.exists()
            or any(key.upper().startswith(CREDENTIAL_ENV) for key in environ)):
        raise Refusal('executor must hold no listener state or credential')


class Qualification:
    def __init__(self, request, work=Path('/work'), evidence=Path('/evidence')):
        self.request = request
        self.directory = work / request.request_id
        self.root = self.directory / 'source'
        self.evidence = evidence
        self.start = time.monotonic()
        self.owns_data = False
        self.report = {'schema': 1, 'request': request.__dict__, 'status': 'FAIL_SETUP',
                       'steps': [], 'registration': 'NOT_RUN', 'job_id': None,
                       'artifact_upload': 'NOT_RUN', 'job_log_download': 'NOT_RUN'}

    def run(self, args, *, env=None, cwd=None, check=True):
        remaining = TIMEOUT - (time.monotonic() - self.start)
        if remaining <= 0:
            raise Refusal('35-minute deadline exceeded')
        started = time.monotonic()
        # Logs stay in the disposable container for exact-ID supervisor copy-out.
        log = self.evidence / f'step-{len(self.report["steps"]):03d}.log'
        with log.open('w') as output:
            process = subprocess.Popen(args, cwd=cwd or self.directory,
                                       env=env or base_environment(), stdout=output,
                                       stderr=subprocess.STDOUT, start_new_session=True)
            try:
                code = process.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
                raise Refusal('35-minute command deadline exceeded') from None
        self.report['steps'].append({'command': args, 'exit': code,
                                     'seconds': time.monotonic() - started, 'log': log.name})
        if check and code:
            raise Refusal(f'command failed; see {log.name}')
        return code, log.read_text(errors='replace').strip()

    def execute(self):
        request = self.request
        request.validate()
        verify_hooks()
        check_cgroup()
        refuse_listener_state()
        if Path('/var/run/docker.sock').exists() or Path('/opt/mjobs-main-integration/source').exists():
            raise Refusal('socket or baked source present')
        if any(self.evidence.iterdir()):
            raise Refusal('evidence directory must be fresh')
        self.directory.mkdir(mode=0o700)  # Fail on reuse, never erase old data.
        self.owns_data = True
        fetch_env = dict(base_environment(), HTTPS_PROXY=PROXY, HTTP_PROXY=PROXY,
                         https_proxy=PROXY, http_proxy=PROXY)
        self.report['egress_probe'] = probe_denied([('1.1.1.1', 443), ('169.254.169.254', 443)])
        if self.report['egress_probe']['status'] != 'PASS':
            raise Refusal('direct egress denial not proven')
        self.run(['git', 'init', str(self.root)], env=fetch_env)
        self.run(['git', 'remote', 'add', 'origin', 'https://github.com/M-TechLabs/MJobs.git'],
                 env=fetch_env, cwd=self.root)
        self.run(['git', 'fetch', '--force', '--tags', 'origin',
                  '+refs/heads/*:refs/remotes/origin/*', '+refs/tags/*:refs/tags/*'],
                 env=fetch_env, cwd=self.root)
        remote_ref = 'refs/remotes/origin/' + request.source_ref[len('refs/heads/'):]
        if self.run(['git', 'rev-parse', remote_ref], cwd=self.root)[1] != request.source_sha:
            raise Refusal('requested branch no longer names requested SHA')
        self.run(['git', 'checkout', '--detach', request.source_sha], cwd=self.root)
        if (self.run(['git', 'rev-parse', 'HEAD'], cwd=self.root)[1] != request.source_sha
                or self.run(['git', 'status', '--porcelain'], cwd=self.root)[1]
                or self.run(['git', 'rev-parse', '--is-shallow-repository'], cwd=self.root)[1] != 'false'):
            raise Refusal('source identity or clean/full checkout mismatch')
        self.report['source_tree'] = self.run(['git', 'rev-parse', 'HEAD^{tree}'], cwd=self.root)[1]
        self.run(['git', 'show-ref'], cwd=self.root)
        if digest(self.root / 'tools/ci/integration_timings.json') != request.profile_sha256:
            raise Refusal('scheduling profile drift')
        binding = json.loads(Path('/opt/mjobs/b1/input-binding.json').read_text())
        self.report['dependencies'] = validate_inputs(self.root, binding)
        self.report['versions'] = {name: self.run(args)[1] for name, args in {
            'python': ['python', '--version'], 'node': ['node', '--version'],
            'npm': ['npm', '--version'], 'postgres': [PG + 'postgres', '--version'],
            'redis': ['redis-server', '--version'], 'locales': ['locale', '-a']}.items()}
        for name, expected in binding['versions'].items():
            if self.report['versions'][name] != expected:
                raise Refusal('installed tool version drift: ' + name)
        self.run(['python', '-m', 'pip', 'check'])
        self.run(['npm', 'ci', '--prefix', 'apps/web', '--no-audit', '--no-fund'], env=fetch_env, cwd=self.root)
        self.run(['npm', 'run', 'build', '--prefix', 'apps/web'], cwd=self.root)
        self.report['app_sha'] = request.source_sha
        self.report['built_app_hashes'] = {str(p.relative_to(self.root)): digest(p)
                                         for p in (self.root / 'apps/web/dist').rglob('*') if p.is_file()}
        self.start_databases()
        env = shard_environment(self.root, request)
        for db in DATABASES:
            self.run([PG + 'createdb', '-h', '127.0.0.1', '-U', 'mjobs', db], env=env)
        sql = ['psql', '-h', '127.0.0.1', '-U', 'mjobs', '-d', 'mjobs_test', '-Atc',
               'SELECT datcollate FROM pg_database WHERE datname = current_database()']
        if self.run(sql, env=env)[1] != 'en_US.utf8':
            raise Refusal('database locale mismatch')
        if self.run(sql, env=dict(env, PGPASSWORD='wrong-fixture-password'), check=False)[0] == 0:
            raise Refusal('database password negative control failed')
        self.report['setup_seconds'] = time.monotonic() - self.start
        started = time.monotonic()
        code, _ = self.run(['python', '-m', 'tools.ci.run_shard', '--suite', 'integration',
                            '--index', str(request.shard), '--count', '8', '--hosted'],
                           env=env, cwd=self.root, check=False)
        self.report['test_seconds'] = time.monotonic() - started
        self.report['test_exit'] = code
        self.report['status'] = 'EXECUTED_PENDING_COMPARISON' if code == 0 else 'FAIL_TESTS'
        self.report['outcomes'] = {str(p.relative_to(self.root)): digest(p)
                                   for p in (self.root / 'outputs/ci').glob('*') if p.is_file()}

    def start_databases(self):
        password = self.directory / 'password'
        password.write_text('synthetic-test-only\n')
        password.chmod(0o600)
        try:
            self.run([PG + 'initdb', '--locale=en_US.utf8', '--encoding=UTF8', '-U', 'mjobs',
                      '--auth-local=trust', '--auth-host=scram-sha-256', '--pwfile=' + str(password),
                      '-D', str(self.directory / 'pg')])
        finally:
            password.unlink()
        self.run([PG + 'pg_ctl', '-D', str(self.directory / 'pg'), '-l', str(self.evidence / 'postgres.log'),
                  '-o', '-h 127.0.0.1 -k ' + str(self.directory), '-w', 'start'])
        self.run(['redis-server', '--bind', '127.0.0.1', '--daemonize', 'yes', '--pidfile',
                  str(self.directory / 'redis.pid'), '--logfile', str(self.evidence / 'redis.log'),
                  '--dir', str(self.directory)])

    def finish(self):
        if not self.owns_data:
            return
        # These target only this request's disposable data and loopback service.
        # The supervisor must still kill/remove the exact owned container on timeout.
        for args in ([PG + 'pg_ctl', '-D', str(self.directory / 'pg'), '-m', 'immediate', 'stop'],
                     ['redis-cli', '-h', '127.0.0.1', 'shutdown', 'nosave']):
            try:
                subprocess.run(args, env=base_environment(), capture_output=True, timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass
        self.report['total_seconds'] = time.monotonic() - self.start
        self.report['cleanup'] = 'SUPERVISOR_EXACT_ID_CLEANUP_REQUIRED'
        self.evidence.joinpath('runtime.json').write_text(json.dumps(self.report, indent=2) + '\n')


def listener_environment():
    """Clean listener environment; only the listener and its job step see the proxy."""
    return dict(base_environment(), HOME='/work/home', HTTPS_PROXY=PROXY, HTTP_PROXY=PROXY,
                ACTIONS_RUNNER_HOOK_JOB_STARTED='/opt/mjobs/b1/job-started.sh',
                DOTNET_CLI_TELEMETRY_OPTOUT='1', DOTNET_EnableDiagnostics='0', DOTNET_NOLOGO='1')


def listen(stream):
    try:
        verify_hooks()
        check_cgroup(role='listener')
        pilot_job.verify_tree(pilot_job.TEMPLATE)
        Path('/work/home').mkdir(mode=0o700)
        code = pilot_job.start_listener(stream, os.environ, listener_environment())
    except Exception:  # noqa: BLE001 - never echo anything that saw the runner config
        print('b1: listener refused or failed', file=sys.stderr)
        return 1
    return 0 if code == 0 else 1


def finished_report(qualification):
    """Finish, then return this run's complete runtime report bytes, or None."""
    try:
        qualification.finish()
        if not qualification.owns_data:  # Anything on disk belongs to another run.
            return None
        raw = (qualification.evidence / 'runtime.json').read_bytes()
        value = json.loads(raw)
        if (value['status'] != qualification.report['status']
                or value['request'] != qualification.request.__dict__):
            return None
        return raw
    except Exception:  # noqa: BLE001 - a failed finish must still produce a receipt
        return None


def run_job(identity):
    """Relay the host's executor result for this exact job. Runs no application code."""
    record, reason = None, 'admission'
    try:
        verify_hooks()
        record = pilot_job.load_admission(verify_owned)
        reason = 'identity'
        pilot_job.check_environment(record, os.environ)
        pilot_job.match_job(record, identity)
        reason = 'replay'
        pilot_job.claim()
    except (OSError, ValueError, KeyError):
        pilot_job.write_receipt(pilot_job.receipt('REFUSED', reason))
        print('b1: job refused: ' + reason, file=sys.stderr)
        return 2
    result, status, reason = None, 'FAIL_SETUP', 'setup'
    try:
        _, admission_sha256 = pilot_job.read_record(verify_owned, pilot_job.ADMISSION)
        value = pilot_job.wait_for_result(
            lambda: pilot_job.read_record(verify_owned, pilot_job.RESULT)[0], record['stop_at'])
        result = pilot_job.validate_result(value, record, admission_sha256)
        status = result['status']
        reason = {'EXECUTED_PENDING_COMPARISON': None, 'FAIL_TESTS': 'tests'}.get(status, 'setup')
    except pilot_job.Late:
        reason = 'deadline'
    except Exception:  # noqa: BLE001 - every failure still produces a receipt
        pass
    digest_value = pilot_job.write_receipt(pilot_job.receipt(status, reason, record, result))
    if digest_value is None:
        print('b1: receipt not written', file=sys.stderr)
        return 1
    print('b1-receipt sha256=' + digest_value)
    return 0 if status == 'EXECUTED_PENDING_COMPARISON' else 1


def main(argv=None, stream=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ['job']:
        try:
            identity = job_identity(argv[1:])
        except ValueError:
            print('b1: invalid job identity', file=sys.stderr)
            return 2
        return run_job(identity)
    if argv == ['listen']:
        return listen(stream or sys.stdin.buffer)
    if argv != ['qualify']:
        print('b1: no work selected; refused', file=sys.stderr)
        return 2
    qualification = None
    try:
        request = Request.parse((stream or sys.stdin.buffer).read(8193))
        qualification = Qualification(request)
        qualification.execute()
        code = 0 if qualification.report['test_exit'] == 0 else 1
        finishing, qualification = qualification, None
        if finished_report(finishing) is None:
            print('b1: runtime report incomplete', file=sys.stderr)
            return 1
        return code
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        if qualification:
            qualification.report['error'] = str(exc)
        print('b1: qualification refused or failed', file=sys.stderr)
        return 1
    finally:
        if qualification:
            qualification.finish()


if __name__ == '__main__':
    sys.exit(main())
