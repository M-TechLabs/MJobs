"""Fail-closed, no-agent Windows Docker Desktop updater for MJobs main.
Uses a hidden scheduled task; no active developer worktree is changed.
"""
from __future__ import annotations
import datetime as dt
import hashlib
import json
import math
import os
if os.name == 'nt':
    import msvcrt
else:
    msvcrt = None
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request

HOME = Path(os.environ.get('LOCALAPPDATA') or (Path.home() / '.local' / 'share')) / 'MJobsMicro'
BASE = Path(r'C:\Tools\Dev\MJobs-Micro')
OPS_PYTHON = Path(r'C:\Tools\Dev\MJobs\.venv\Scripts\python.exe')
STATE = HOME / 'state.json'
LOG = HOME / 'update.log'
REPOSITORY = 'M-TechLabs/MJobs'
REQUIRED = ('Deployment / candidate', 'CI / required',
            'Integration / PostgreSQL and Redis', 'Security / secret scan')
WRITERS = ('api', 'worker', 'source-worker', 'document-worker', 'ai-worker',
           'company-discovery-worker', 'scheduler')
PORT = '18801'
PUBLIC_HOST = 'mjobs.m-techlabs.com'
MAX_BACKUP_DIAGNOSTIC_BYTES = 8192
MAX_COMMAND_OUTPUT_BYTES = 8 * 1024 * 1024
COMMAND_POLL_SECONDS = 0.01
BACKUP_REFUSALS = {
    'BACKUP_POSTGRES_NOT_RUNNING': ('PostgreSQL must be running for a logical backup',),
    'BACKUP_ENV_MISSING': ('Project-local .env is missing; run python -m cli.init_env first',),
    'BACKUP_DESTINATION_EXISTS': (
        'Backup destination already exists; choose a new path',
        'Backup destination appeared during capture; refusing overwrite',
    ),
    'BACKUP_DESTINATION_UNSAFE': ('Backup destination contains an unsafe link',),
    'BACKUP_DESTINATION_PARENT_MISSING': ('Backup parent directory does not exist',),
    'BACKUP_RUNTIME_CONFIGURATION_INVALID': (
        'Backup runtime configuration is invalid',
        'Backup runtime configuration does not match its workspace mode',
        'Backup runtime configuration contains unsupported settings',
        'Backup runtime configuration has an invalid mock mode',
        'Backup runtime configuration contains an invalid setting',
        'API runtime configuration could not be safely captured',
        'Backup runtime configuration exceeds its size limit',
        'Backup runtime configuration is not valid JSON',
    ),
    'BACKUP_DATABASE_METADATA_INVALID': (
        'Database backup metadata is missing or ambiguous',
        'Database operation mode is not bound',
    ),
    'BACKUP_CONTAINER_OWNERSHIP_MISMATCH': ('Container belongs to another project',),
    'BACKUP_ARCHIVE_INVALID': (
        'Backup inventory could not be read',
        'Backup directory is a symbolic link',
        'Backup directory is missing or is a symbolic link',
        'Backup document directory is missing or unsafe',
        'Backup manifest is missing or is a symbolic link',
        'Backup manifest is not valid JSON',
        'Unsupported backup manifest version',
        'Backup contains unlisted or missing files',
        'Backup configuration snapshot is incomplete',
        'Archived Compose source does not match its recorded hash',
    ),
}
BACKUP_ACTIONS = {
    'Inspect project services': 'INSPECT_SERVICES',
    'Locate api container': 'LOCATE_API',
    'Locate mock container': 'LOCATE_MOCK',
    'Check container ownership': 'CHECK_OWNERSHIP',
    'Read database backup metadata': 'READ_DATABASE_METADATA',
    'Dump PostgreSQL': 'DATABASE_DUMP',
    'Copy project documents': 'COPY_DOCUMENTS',
    'Inspect API runtime configuration': 'INSPECT_RUNTIME_CONFIGURATION',
    'Copy fixture provider receipts': 'COPY_FIXTURE_RECEIPTS',
}

def log(message):
    HOME.mkdir(parents=True, exist_ok=True)
    timestamp = dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')
    if LOG.exists() and LOG.stat().st_size > 256_000:
        LOG.replace(LOG.with_suffix('.old.log'))
    with LOG.open('a', encoding='utf-8') as stream:
        stream.write(f'{timestamp} {message}\n')

def backup_failure_code(stderr):
    """Recognize fixed legacy CLI refusals; never retain child output or paths."""
    fallback = 'BACKUP_FAILURE_UNCLASSIFIED'
    if (not isinstance(stderr, str) or len(stderr) > MAX_BACKUP_DIAGNOSTIC_BYTES
            or len(stderr.encode('utf-8', errors='replace')) > MAX_BACKUP_DIAGNOSTIC_BYTES):
        return fallback
    # Accept one normal CLI line ending, but no extra lines, prefixes or suffixes.
    message = stderr.removesuffix('\n').removesuffix('\r')
    prefix = 'Backup refused: '
    if not message.startswith(prefix) or '\n' in message or '\r' in message:
        return fallback
    detail = message[len(prefix):]
    for code, messages in BACKUP_REFUSALS.items():
        if detail in messages:
            return code
    for service in (*WRITERS, 'migrate'):
        if detail == f'Stop {service} before backing up the database and documents':
            return 'BACKUP_WRITER_' + service.upper().replace('-', '_') + '_NOT_STOPPED'
    if detail == 'Stop mock before backing up fixture receipts':
        return 'BACKUP_FIXTURE_NOT_STOPPED'
    for service in ('api', 'mock'):
        if detail == f'Exactly one {service} container is required':
            return 'BACKUP_' + service.upper() + '_CONTAINER_AMBIGUOUS'
    for action, code in BACKUP_ACTIONS.items():
        if detail == f'{action} could not complete; inspect Docker state':
            return f'BACKUP_{code}_UNAVAILABLE'
        if detail == f'{action} exceeded the captured-output limit':
            return f'BACKUP_{code}_OUTPUT_LIMIT'
        if re.fullmatch(re.escape(action) + r' failed with exit code -?[0-9]{1,10}; inspect Docker logs', detail):
            return f'BACKUP_{code}_FAILED'
    return fallback

class CommandCaptureError(RuntimeError):
    """A fixed, content-free failure code from the owned command boundary."""


def _run_captured(args, *, cwd=None, env=None, timeout=120, cancelled=None):
    """Capture both pipes without blocking reads, reader threads or silent truncation.

    Python 3.12 supports nonblocking pipes on Windows as well as POSIX. The
    deadline includes draining pipes after the direct child exits: inherited
    handles must not turn process completion into an unbounded wait. Only the
    child created here is terminated; unrelated processes are never selected.
    """
    if (type(timeout) not in (int, float) or timeout <= 0 or timeout > 7200
            or not math.isfinite(timeout)):
        raise CommandCaptureError('COMMAND_TIMEOUT_INVALID')
    deadline = time.monotonic() + timeout
    process = None
    try:
        if cancelled is not None and cancelled():
            raise CommandCaptureError('COMMAND_CANCELLED')
        try:
            process = subprocess.Popen(
                args, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
                shell=False, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
        except OSError:
            raise CommandCaptureError('COMMAND_START_FAILED') from None
        retained = [bytearray(), bytearray()]
        total = 0
        streams = {process.stdout: retained[0], process.stderr: retained[1]}
        try:
            for stream in streams:
                os.set_blocking(stream.fileno(), False)
        except (OSError, ValueError):
            raise CommandCaptureError('COMMAND_PIPE_UNAVAILABLE') from None
        while streams or process.poll() is None:
            if cancelled is not None and cancelled():
                raise CommandCaptureError('COMMAND_CANCELLED')
            if time.monotonic() >= deadline:
                raise CommandCaptureError('COMMAND_TIMEOUT')
            received = False
            for stream, output in list(streams.items()):
                # Bound each turn so a continuous writer cannot starve the
                # deadline, cancellation check, or the other output pipe.
                for _ in range(4):
                    try:
                        chunk = stream.read(65536)
                    except (OSError, ValueError):
                        raise CommandCaptureError('COMMAND_READ_FAILED') from None
                    if chunk is None:
                        break
                    if not chunk:
                        del streams[stream]
                        break
                    received = True
                    total += len(chunk)
                    if total > MAX_COMMAND_OUTPUT_BYTES:
                        raise CommandCaptureError('COMMAND_OUTPUT_LIMIT')
                    output.extend(chunk)
            if not received and (streams or process.poll() is None):
                time.sleep(min(COMMAND_POLL_SECONDS, max(0, deadline - time.monotonic())))
        return subprocess.CompletedProcess(
            [], process.returncode,
            bytes(retained[0]).decode('utf-8', errors='replace').replace('\r\n', '\n'),
            bytes(retained[1]).decode('utf-8', errors='replace').replace('\r\n', '\n'),
        )
    finally:
        if process is not None:
            # Unbuffered FileIO close cannot wait on a blocked reader thread.
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            if process.poll() is None:
                try:
                    process.terminate()
                except OSError:
                    pass
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    try:
                        process.kill()
                    except OSError:
                        pass
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        raise CommandCaptureError('COMMAND_CLEANUP_TIMEOUT') from None


def command(args, *, cwd=None, env=None, timeout=120, label='command',
            backup_diagnostics=False, cancelled=None):
    try:
        proc = _run_captured(args, cwd=cwd, env=env, timeout=timeout, cancelled=cancelled)
    except CommandCaptureError as error:
        code = str(error)
        if backup_diagnostics and code == 'COMMAND_TIMEOUT':
            raise RuntimeError(f'{label} timed out [BACKUP_COMMAND_TIMEOUT]') from None
        raise RuntimeError(f'{label} could not complete [{code}]') from None
    if proc.returncode:
        diagnostic = f' [{backup_failure_code(proc.stderr)}]' if backup_diagnostics else ''
        raise RuntimeError(f'{label} failed (exit {proc.returncode})' + diagnostic)
    return proc.stdout.strip()

def main_sha():
    value = command(['gh', 'api', f'repos/{REPOSITORY}/branches/main',
                     '--jq', '.commit.sha'], timeout=30, label='read main commit')
    if not re.fullmatch('[0-9a-f]{40}', value):
        raise RuntimeError('Main SHA is not a full lowercase commit')
    return value

def check_runs(sha):
    if not isinstance(sha, str) or not re.fullmatch('[0-9a-f]{40}', sha):
        raise RuntimeError('Invalid commit for independent checks')
    pages = json.loads(command(
        ['gh', 'api', '--paginate', '--slurp',
         f'repos/{REPOSITORY}/commits/{sha}/check-runs?filter=all&per_page=100'],
        timeout=120, label='read all independent checks'))
    if not isinstance(pages, list) or not pages or not isinstance(pages[0], dict):
        raise RuntimeError('Invalid paginated check response; fail closed')
    expected = pages[0].get('total_count')
    if type(expected) is not int or expected < 0:
        raise RuntimeError('Invalid check count; fail closed')
    runs = {}
    for page in pages:
        if (not isinstance(page, dict)
                or type(page.get('total_count')) is not int
                or page['total_count'] != expected
                or not isinstance(page.get('check_runs'), list)):
            raise RuntimeError('Check pages changed or are incomplete; fail closed')
        for entry in page['check_runs']:
            if (not isinstance(entry, dict)
                    or type(entry.get('id')) is not int or entry['id'] <= 0
                    or entry.get('head_sha') != sha):
                raise RuntimeError('Invalid check identity or commit; fail closed')
            if entry['id'] in runs:
                raise RuntimeError('Duplicate check across pages; retry next cycle')
            runs[entry['id']] = entry
    if len(runs) != expected:
        raise RuntimeError('Incomplete check pagination; fail closed')
    return list(runs.values())

def checks_pass(sha):
    rows = {}
    for entry in check_runs(sha):
        name = entry.get('name')
        app = entry.get('app')
        if (name not in REQUIRED or not isinstance(app, dict)
                or app.get('slug') != 'github-actions'):
            continue
        # A newly queued run may have no started_at. Its newer ID must still
        # supersede an older success, or an in-progress rerun could be bypassed.
        if name not in rows or entry['id'] > rows[name]['id']:
            rows[name] = entry
    return all(name in rows and rows[name].get('status') == 'completed'
               and rows[name].get('conclusion') == 'success' for name in REQUIRED)

def migration_digest(source):
    source = Path(source)
    paths = sorted((source / 'migrations').rglob('*.py')) + [source / 'alembic.ini']
    if not all(p.is_file() for p in paths) or len(paths) < 2:
        raise RuntimeError('Incomplete migration source')
    checksum = hashlib.sha256()
    for item in paths:
        checksum.update(item.relative_to(source).as_posix().encode('utf-8') + b'\0')
        checksum.update(hashlib.sha256(item.read_bytes()).digest())
    return checksum.hexdigest()

def require_plain_path(path):
    """Reject redirected existing components, including Windows junctions."""
    path = Path(path).absolute()
    # lstat avoids following only its final component. Check ancestors
    # first so a descendant probe cannot traverse an unchecked redirect.
    for item in reversed((path, *path.parents)):
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, 'st_file_attributes', 0)
                & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)):
            raise RuntimeError('Redirected deployment path; requires reconciliation')


HOME_CONFIGURATION_ERROR = 'MJOBS_MICRO_HOME_INVALID'


def _explicit_home_path(value):
    """Parse one literal drive-rooted Windows path, without expanding anything."""
    if (not isinstance(value, str) or not 3 < len(value) <= 32767
            or value != value.strip()
            or not re.match(r'^[A-Za-z]:[\\/]', value)
            or any(ord(character) < 32 or ord(character) == 127 for character in value)
            or any(character in value[2:] for character in '<>:"|?*%$')):
        raise RuntimeError(HOME_CONFIGURATION_ERROR)
    components = value[3:].replace('\\', '/').split('/')
    if components[-1] == '':
        components.pop()
    if (not components or any(not component or component in ('.', '..')
                             or component.endswith((' ', '.'))
                             or PureWindowsPath(component).is_reserved()
                             for component in components)):
        raise RuntimeError(HOME_CONFIGURATION_ERROR)
    return PureWindowsPath(value)


def _require_local_drive(anchor):
    """Reject network, removable and unknown roots; never resolve a UNC."""
    import ctypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    drive_type = kernel.GetDriveTypeW
    drive_type.argtypes = [ctypes.c_wchar_p]
    drive_type.restype = ctypes.c_uint
    if drive_type(anchor) != 3:  # DRIVE_FIXED
        raise RuntimeError(HOME_CONFIGURATION_ERROR)


def _require_home_layout(home):
    """Check plain paths and entry types only; this is NOT an NTFS privacy proof."""
    entries = (
        (home, True, True), (home / 'config', True, True),
        (home / 'releases', True, False), (home / 'backups', True, False),
        *((home / name, False, False) for name in (
            'state.json', 'state.new.json', 'update.lock', 'update.log',
            'update.old.log', 'update.py')),
        (home / 'config' / '.env', False, False),
        (home / 'config' / 'compose.micro.yml', False, False),
    )
    for path, directory, required in entries:
        require_plain_path(path)
        try:
            info = path.stat()
        except FileNotFoundError:
            if required:
                raise RuntimeError(HOME_CONFIGURATION_ERROR) from None
            continue
        expected_type = stat.S_ISDIR if directory else stat.S_ISREG
        if not expected_type(info.st_mode):
            raise RuntimeError(HOME_CONFIGURATION_ERROR)


def configure_deployment_home(environment=os.environ):
    """Apply an explicit, already bootstrapped app root before updater effects.

    Absence leaves legacy globals untouched, including callers' injected paths.
    This function neither creates a root nor migrates, copies or qualifies it.
    The captured environment mapping also keeps the legacy main() test seam.
    """
    global HOME, BASE, STATE, LOG

    if 'MJOBS_MICRO_HOME' not in environment:
        return False
    try:
        windows_path = _explicit_home_path(environment['MJOBS_MICRO_HOME'])
        _require_local_drive(windows_path.anchor)
        home = Path(str(windows_path))
        _require_home_layout(home)
    except Exception:
        raise RuntimeError(HOME_CONFIGURATION_ERROR) from None
    HOME, BASE = home, home / 'config'
    STATE, LOG = home / 'state.json', home / 'update.log'
    return True

def candidate_git_environment():
    """Use identical checkout and verification rules regardless of host Git settings."""
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_OPTIONAL_LOCKS='0')
    return env

def verify_candidate(source, sha):
    """Reuse only an independent, unchanged clone at the expected release path."""
    source = Path(source).absolute()
    if (not isinstance(sha, str) or not re.fullmatch('[0-9a-f]{40}', sha)
            or source != (HOME / 'releases' / sha).absolute()):
        raise RuntimeError('Unexpected candidate path or commit')
    require_plain_path(source)
    if not source.is_dir() or not (source / '.git').is_dir():
        raise RuntimeError('Candidate is not an independent clone; requires reconciliation')

    def walk_error(error):
        raise RuntimeError('Cannot inspect candidate paths') from error

    for root, directories, files in os.walk(source, followlinks=False, onerror=walk_error):
        for name in directories + files:
            item = Path(root) / name
            info = item.lstat()
            if (not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
                    or getattr(info, 'st_file_attributes', 0)
                    & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)):
                raise RuntimeError('Redirected or special candidate entry; requires reconciliation')

    # Ignore ambient Git overrides; do not execute cached local hooks or filters.
    env = candidate_git_environment()

    def git(*args):
        return command(['git', '--no-replace-objects', '-c', 'core.fsmonitor=false',
                        *args], cwd=source, env=env, label='verify release clone')

    allowed_config = {'core.repositoryformatversion', 'core.filemode', 'core.bare',
                      'core.logallrefupdates', 'core.symlinks', 'core.ignorecase',
                      'core.longpaths', 'remote.origin.url', 'remote.origin.fetch',
                      'branch.main.remote', 'branch.main.merge'}
    keys = git('config', '--local', '--no-includes', '--name-only', '--list').splitlines()
    if any(key.lower() not in allowed_config for key in keys):
        raise RuntimeError('Unexpected candidate Git configuration; requires reconciliation')
    if (source / '.git' / 'objects' / 'info' / 'alternates').exists():
        raise RuntimeError('Candidate uses external Git objects; requires reconciliation')
    if (Path(git('rev-parse', '--show-toplevel')).absolute() != source
            or Path(git('rev-parse', '--absolute-git-dir')).absolute() != source / '.git'
            or (source / git('rev-parse', '--git-common-dir')).absolute() != source / '.git'
            or git('remote', 'get-url', '--all', 'origin') != f'https://github.com/{REPOSITORY}.git'
            or git('rev-parse', 'HEAD') != sha):
        raise RuntimeError('Candidate provenance or commit mismatch; requires reconciliation')
    if git('status', '--porcelain=v1', '--untracked-files=no', '--ignore-submodules=none'):
        raise RuntimeError('Candidate tracked files changed; requires reconciliation')
    if any(entry and not entry.startswith('H ')
           for entry in git('ls-files', '-v', '-z').split('\0')):
        raise RuntimeError('Candidate index hides tracked changes; requires reconciliation')
    overlays = {'.env', 'compose.micro.yml'}
    if git('ls-files', '-z', '--', *sorted(overlays)):
        raise RuntimeError('Candidate tracks a private deployment overlay')
    # The status tag preserves leading whitespace in names through command().strip().
    extras = (git('ls-files', '-t', '--others', '--exclude-standard', '-z') + '\0'
              + git('ls-files', '-t', '--others', '--ignored', '--exclude-standard', '-z'))
    if any(entry and (not entry.startswith('? ') or entry[2:] not in overlays)
           for entry in extras.split('\0')):
        raise RuntimeError('Unknown candidate files; requires reconciliation')
    if any((source / name).exists() and not (source / name).is_file() for name in overlays):
        raise RuntimeError('Invalid candidate overlay; requires reconciliation')

def prepare_candidate(sha):
    if not isinstance(sha, str) or not re.fullmatch('[0-9a-f]{40}', sha):
        raise RuntimeError('Invalid candidate commit')
    source = HOME / 'releases' / sha
    require_plain_path(source)
    if not source.exists():
        source.parent.mkdir(parents=True, exist_ok=True)
        log(f'Cloning verified main candidate {sha[:12]}')
        command(['git', '-c', 'core.longpaths=true', 'clone', '--depth', '1',
                 '--branch', 'main', f'https://github.com/{REPOSITORY}.git', str(source)],
                env=candidate_git_environment(), timeout=240, label='clone exact main')
    verify_candidate(source, sha)
    return source

def compose(source, sha, image, *args, timeout=300):
    env = os.environ.copy()
    env.update(MJOBS_IMAGE=image, MJOBS_DEPLOY_SHA=sha, MJOBS_PORT=PORT,
               MJOBS_OPERATION_MODE='PERSONAL', MJOBS_COMPOSE_MOCK='0',
               MJOBS_PUBLIC_HOST=PUBLIC_HOST)
    return command(['docker', 'compose', '-f', str(Path(source) / 'compose.yml'),
                    '-f', str(Path(source) / 'compose.micro.yml'),
                    '-p', 'mjobs-micro', *args], cwd=source, env=env,
                   timeout=timeout, label='MJobs Compose')

def ready(expected, timeout=150):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f'http://127.0.0.1:{PORT}/ready', timeout=4) as response:
                check = json.load(response)
            with urllib.request.urlopen(f'http://127.0.0.1:{PORT}/__deployment', timeout=4) as response:
                version = json.load(response)
            if (check.get('status') == 'ready' and version.get('commit') == expected
                    and version.get('operation_mode') == 'PERSONAL'):
                return
        except (urllib.error.URLError, OSError, ValueError, TimeoutError):
            pass
        time.sleep(3)
    raise RuntimeError('Readiness or deployed commit mismatch')

def atomic_state(data):
    temp = STATE.with_suffix('.new.json')
    with temp.open('w', encoding='utf-8') as stream:
        json.dump(data, stream, indent=2, sort_keys=True)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, STATE)

def run_update(*, explicit_home=False):
    if explicit_home:
        try:
            if (BASE != HOME / 'config' or STATE != HOME / 'state.json'
                    or LOG != HOME / 'update.log'):
                raise RuntimeError(HOME_CONFIGURATION_ERROR)
            _require_home_layout(HOME)
        except Exception:
            raise RuntimeError(HOME_CONFIGURATION_ERROR) from None
    if not (STATE.is_file() and BASE.is_dir() and OPS_PYTHON.is_file()):
        raise RuntimeError('MJobs micro baseline or backup runtime missing')
    previous = json.loads(STATE.read_text(encoding='utf-8'))
    old_sha = previous.get('sha', '')
    old_image = previous.get('image', '')
    if (not isinstance(old_sha, str) or not re.fullmatch('[0-9a-f]{40}', old_sha)
            or old_image != 'mjobs-micro:sha-' + old_sha):
        raise RuntimeError('Invalid protected deployment state')
    source_value = previous.get('source', '')
    if explicit_home:
        # Admit the exact relocated release path before constructing or probing
        # the stored path. An outside or UNC value must not reach the filesystem.
        if source_value != str(HOME / 'releases' / old_sha):
            raise RuntimeError('Invalid relocated deployment source')
    if not isinstance(source_value, str) or not source_value:
        raise RuntimeError('Invalid protected deployment state')
    old_source = Path(source_value)
    require_plain_path(old_source)
    if not old_source.is_dir():
        raise RuntimeError('Invalid protected deployment state')
    if explicit_home:
        # Verify the existing Git/source contract before GitHub, migration
        # reads, Docker, backup, or trusting a no-op main == old_sha result.
        verify_candidate(old_source, old_sha)
    sha = main_sha()
    if sha == old_sha:
        return
    if not checks_pass(sha):
        log(f'No verified deployment candidate for main {sha[:12]}; retaining {old_sha[:12]}')
        return
    source = prepare_candidate(sha)
    if migration_digest(source) != migration_digest(old_source):
        raise RuntimeError('New migrations require offline guarded review; no automatic rollout')
    if ('MJOBS_PUBLIC_HOST' not in (source / 'compose.yml').read_text(encoding='utf-8')
            or 'MJOBS_IMAGE' not in (source / 'compose.yml').read_text(encoding='utf-8')):
        raise RuntimeError('Candidate lacks external-host deployment contract')
    for filename in ('.env', 'compose.micro.yml'):
        require_plain_path(BASE / filename)
        require_plain_path(source / filename)
        if not (BASE / filename).is_file():
            raise RuntimeError('Missing protected deployment overlay')
        shutil.copy2(BASE / filename, source / filename)
    image = 'mjobs-micro:sha-' + sha
    log('Building full tested image from verified source (no code agents)')
    command(['docker', 'build', '-f', 'infra/docker/Dockerfile', '-t', image, '.'],
            cwd=source, timeout=4500, label='validated Docker image build')
    verify_candidate(source, sha)
    if main_sha() != sha or not checks_pass(sha):
        raise RuntimeError('Candidate was superseded or checks changed before deployment')

    stopped = False
    try:
        stopped = True
        compose(old_source, old_sha, old_image, 'stop', *WRITERS, timeout=180)
        archive = HOME / 'backups' / (dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
                                        + '-' + old_sha[:12])
        archive.parent.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env.update(MJOBS_IMAGE=old_image, MJOBS_PORT=PORT,
                   MJOBS_OPERATION_MODE='PERSONAL', MJOBS_COMPOSE_MOCK='0')
        command([str(OPS_PYTHON), '-m', 'cli.local_backup', 'backup',
                 '--project', 'mjobs-micro', '--archive', str(archive)],
                cwd=old_source, env=env, timeout=900, label='quiescent backup', backup_diagnostics=True)
        command([str(OPS_PYTHON), '-m', 'cli.local_backup', 'verify',
                 '--archive', str(archive)], cwd=old_source, timeout=180,
                label='verify backup', backup_diagnostics=True)
        log('Protected database and document backup verified; switching MJobs only')
        compose(source, sha, image, 'up', '-d', '--no-build', timeout=600)
        ready(sha)
    except Exception:
        if stopped:
            log('Candidate failed after writers stopped: restoring previous image')
            try:
                compose(old_source, old_sha, old_image, 'up', '-d', '--no-build', timeout=300)
                ready(old_sha)
                log('Rollback healthy')
            except Exception:
                log('CRITICAL: prior-image rollback failed; preserve all Docker volumes and archives')
        raise
    atomic_state({'sha': sha, 'image': image, 'source': str(source),
                  'deployed_at': dt.datetime.now(dt.timezone.utc).isoformat()})
    log(f'SUCCESS: deployed validated main SHA {sha}')

def main():
    global HOME, BASE, STATE, LOG

    previous_paths = HOME, BASE, STATE, LOG
    try:
        try:
            explicit_home = configure_deployment_home()
        except RuntimeError:
            # Invalid explicit input must never create or log to a legacy path.
            if sys.stderr is not None:
                sys.stderr.write('BLOCKED: ' + HOME_CONFIGURATION_ERROR + '\n')
            return 1
        if os.name != 'nt':
            return 2
        if not explicit_home:
            HOME.mkdir(parents=True, exist_ok=True)
        lock = HOME / 'update.lock'
        try:
            with lock.open('a+b') as fp:
                fp.seek(0, os.SEEK_END)
                if fp.tell() == 0:
                    fp.write(b'0')
                    fp.flush()
                fp.seek(0)
                try:
                    msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    return 0
                try:
                    run_update(explicit_home=explicit_home)
                    return 0
                finally:
                    fp.seek(0)
                    msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
        except Exception as error:
            log('BLOCKED: ' + (str(error) if isinstance(error, RuntimeError)
                               else type(error).__name__))
            return 1
    finally:
        # A later invocation without an override must not inherit this selection.
        HOME, BASE, STATE, LOG = previous_paths

if __name__ == '__main__':
    sys.exit(main())
