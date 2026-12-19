#!/usr/bin/env python3
"""Foreground supervisor for ephemeral Stage 1 local MJobs CPU runners.

The supervisor is a host-side, manually started foreground process. It:
  * reads a dedicated fine-grained PAT from Windows Credential Manager, env or stdin;
  * mints a fresh single-use JIT config per launch with generate-jitconfig;
  * launches one attached ``docker run -i`` container per slot with stdin JIT;
  * enforces workspace/VM disk limits and idle/busy watchdogs;
  * cleans up its container, volume and JIT runner id, and reconciles offline
    ``mjobs-local-*`` runner entries by prefix only.

It never starts a Windows service, scheduled task or autostart, never passes a
PAT/JIT config in argv/logs, and never touches unrelated Docker/GitHub objects.
"""
from __future__ import annotations

import argparse
import ctypes
import io
import json
import logging
import logging.handlers
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional


HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE.parent / 'config' / 'runner.json'
DEFAULT_CREDENTIAL_TARGET = 'mjobs-local-runner-pat'
DEFAULT_ENV_VAR = 'MJOBS_LOCAL_RUNNER_PAT'
SECRET_PATTERNS = (
    re.compile(r'github_pat_[A-Za-z0-9_]{20,}'),
    re.compile(r'gh[pousr]_[A-Za-z0-9]{20,}'),
)


class SupervisorError(RuntimeError):
    """Safe, non-secret-bearing supervisor error."""


class ConfigError(SupervisorError):
    pass


class CredentialError(SupervisorError):
    pass


class ApiError(SupervisorError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class WatchdogConfig:
    poll_interval_seconds: float
    workspace_hard_limit_bytes: int
    vm_free_floor_bytes: int
    host_free_floor_bytes: int
    idle_ttl_seconds: float
    busy_max_seconds: float
    startup_timeout_seconds: float
    api_reconcile_interval_seconds: float


@dataclass(frozen=True)
class RunnerProfile:
    name: str
    slots: int
    cpus: int
    memory: str
    memory_swap: str
    pids_limit: int
    shm_size: str
    ulimit_nofile: str
    tmpfs: tuple[str, ...]
    log_driver: str
    log_max_size: str
    log_max_file: int


@dataclass(frozen=True)
class Config:
    repo: str
    runner_prefix: str
    labels: tuple[str, ...]
    runner_group_id: int
    work_folder: str
    image: str
    internal_network: str
    egress_network: str
    proxy_container: str
    proxy_url: str
    profile: RunnerProfile
    container_env: dict[str, str]
    watchdog: WatchdogConfig
    log_max_bytes: int
    log_backup_count: int
    host_free_path: str = 'H:/'


@dataclass
class JitRunner:
    runner_id: int
    name: str
    encoded_jit_config: str


@dataclass
class ActiveRunner:
    slot: int
    name: str
    volume: str
    runner_id: int
    runner_name: str
    process: object
    started_at: float
    idle_since: Optional[float] = None
    busy_since: Optional[float] = None
    last_status: Optional[str] = None
    last_api_check: float = 0.0
    last_disk_alert: Optional[float] = None


class Redactor:
    def __init__(self) -> None:
        self._secrets: set[str] = set()

    def add(self, secret: Optional[str]) -> None:
        if not secret:
            return
        secret = str(secret).strip()
        if secret:
            self._secrets.add(secret)
            encoded = urllib.parse.quote(secret, safe='')
            if encoded != secret:
                self._secrets.add(encoded)

    def discard(self, secret: Optional[str]) -> None:
        if not secret:
            return
        self._secrets.discard(str(secret).strip())

    def redact(self, message: str) -> str:
        text = str(message)
        for secret in sorted(self._secrets, key=len, reverse=True):
            if secret:
                text = text.replace(secret, '[REDACTED]')
        for pattern in SECRET_PATTERNS:
            text = pattern.sub('[REDACTED]', text)
        return text


class SafeLogger:
    def __init__(
        self,
        redactor: Redactor,
        *,
        log_path: Optional[Path] = None,
        max_bytes: int = 10 * 1024 * 1024,
        backup_count: int = 3,
        stream: Optional[io.TextIOBase] = None,
    ) -> None:
        self.redactor = redactor
        self.records: list[str] = []
        self._logger = logging.getLogger(f'mjobs.local-runner.{id(self)}')
        self._logger.setLevel(logging.INFO)
        self._logger.propagate = False
        formatter = logging.Formatter(
            fmt='%(asctime)sZ %(levelname)s %(message)s',
            datefmt='%Y-%m-%dT%H:%M:%S',
        )
        if log_path is not None:
            log_path = Path(log_path)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            handler = logging.handlers.RotatingFileHandler(
                log_path,
                maxBytes=max_bytes,
                backupCount=backup_count,
                encoding='utf-8',
            )
            handler.setFormatter(formatter)
            self._logger.addHandler(handler)
        output = stream if stream is not None else sys.stderr
        handler = logging.StreamHandler(output)
        handler.setFormatter(formatter)
        self._logger.addHandler(handler)

    def _emit(self, level: int, message: str) -> None:
        safe = self.redactor.redact(message)
        self.records.append(safe)
        self._logger.log(level, '%s', safe)

    def info(self, message: str) -> None:
        self._emit(logging.INFO, message)

    def warning(self, message: str) -> None:
        self._emit(logging.WARNING, message)

    def error(self, message: str) -> None:
        self._emit(logging.ERROR, message)

    def alert(self, message: str) -> None:
        self._emit(logging.ERROR, f'ALERT: {message}')


def _load_profile(raw_profile: dict, name: str) -> RunnerProfile:
    profile = RunnerProfile(
        name=name,
        slots=int(raw_profile['slots']),
        cpus=float(raw_profile['cpus']) if isinstance(raw_profile['cpus'], float) else int(raw_profile['cpus']),
        memory=str(raw_profile['memory']),
        memory_swap=str(raw_profile['memory_swap']),
        pids_limit=int(raw_profile['pids_limit']),
        shm_size=str(raw_profile['shm_size']),
        ulimit_nofile=str(raw_profile['ulimit_nofile']),
        tmpfs=tuple(str(item) for item in raw_profile['tmpfs']),
        log_driver=str(raw_profile['log_driver']),
        log_max_size=str(raw_profile['log_max_size']),
        log_max_file=int(raw_profile['log_max_file']),
    )
    if profile.slots not in (1, 2):
        raise ConfigError('Stage 1 supports exactly 1 or 2 runner slots')
    expected_cpus = 2 if profile.slots == 1 else 3
    if profile.cpus != expected_cpus:
        raise ConfigError(
            f'Stage 1 {name} must use --cpus={expected_cpus} for {profile.slots} slot(s)'
        )
    if profile.memory != '4g' or profile.memory_swap != '4g':
        raise ConfigError('Stage 1 requires --memory=4g --memory-swap=4g')
    if profile.pids_limit != 2048 or profile.shm_size != '512m':
        raise ConfigError('Stage 1 requires --pids-limit=2048 --shm-size=512m')
    if profile.ulimit_nofile != '4096:4096':
        raise ConfigError('Stage 1 requires --ulimit nofile=4096:4096')
    if profile.log_driver != 'local' or profile.log_max_size != '10m' or profile.log_max_file != 3:
        raise ConfigError('Stage 1 requires bounded local Docker logging (10m x 3)')
    return profile


def load_config(
    path: Path = DEFAULT_CONFIG,
    *,
    profile: Optional[str] = None,
    slots: Optional[int] = None,
    environ: Optional[dict[str, str]] = None,
) -> Config:
    env = os.environ if environ is None else environ
    raw = json.loads(Path(path).read_text(encoding='utf-8'))
    if raw.get('schema_version') != 1:
        raise ConfigError('runner config schema_version must be 1')
    requested = profile or env.get('MJOBS_RUNNER_PROFILE')
    env_slots = slots if slots is not None else env.get('MJOBS_RUNNER_SLOTS')
    if env_slots is not None and str(env_slots).strip() != '':
        try:
            slot_count = int(env_slots)
        except (TypeError, ValueError) as exc:
            raise ConfigError('MJOBS_RUNNER_SLOTS must be 1 or 2') from exc
        if slot_count not in (1, 2):
            raise ConfigError('MJOBS_RUNNER_SLOTS must be 1 or 2')
        requested = requested or ('stage1_dual' if slot_count == 2 else 'stage1_single')
    requested = requested or raw['default_profile']
    profiles_raw = raw.get('profiles') or {}
    if requested not in profiles_raw:
        raise ConfigError(f'unknown runner profile: {requested}')
    loaded_profile = _load_profile(profiles_raw[requested], requested)
    if env_slots is not None and str(env_slots).strip() != '':
        if int(env_slots) != loaded_profile.slots:
            raise ConfigError('MJOBS_RUNNER_SLOTS conflicts with selected profile')
    watchdog_raw = raw['watchdog']
    watchdog = WatchdogConfig(
        poll_interval_seconds=float(watchdog_raw['poll_interval_seconds']),
        workspace_hard_limit_bytes=int(watchdog_raw['workspace_hard_limit_bytes']),
        vm_free_floor_bytes=int(watchdog_raw['vm_free_floor_bytes']),
        host_free_floor_bytes=int(watchdog_raw['host_free_floor_bytes']),
        idle_ttl_seconds=float(watchdog_raw['idle_ttl_seconds']),
        busy_max_seconds=float(watchdog_raw['busy_max_seconds']),
        startup_timeout_seconds=float(watchdog_raw['startup_timeout_seconds']),
        api_reconcile_interval_seconds=float(watchdog_raw['api_reconcile_interval_seconds']),
    )
    if not (8 * 1024**3 <= watchdog.workspace_hard_limit_bytes <= 10 * 1024**3):
        raise ConfigError('workspace hard limit must be in the 8-10 GiB range')
    if watchdog.vm_free_floor_bytes <= 0 or watchdog.poll_interval_seconds <= 0:
        raise ConfigError('watchdog floors and poll interval must be positive')
    if watchdog.idle_ttl_seconds <= 0 or watchdog.busy_max_seconds <= 0:
        raise ConfigError('idle TTL and busy limit must be positive')
    networks = raw['networks']
    return Config(
        repo=str(raw['repo']),
        runner_prefix=str(raw['runner_prefix']),
        labels=tuple(str(item) for item in raw['labels']),
        runner_group_id=int(raw['runner_group_id']),
        work_folder=str(raw['work_folder']),
        image=str(raw['image']),
        internal_network=str(networks['internal']),
        egress_network=str(networks['egress']),
        proxy_container=str(networks['proxy_container']),
        proxy_url=str(networks['proxy_url']),
        profile=loaded_profile,
        container_env={str(k): str(v) for k, v in raw['container_env'].items()},
        watchdog=watchdog,
        log_max_bytes=int(raw['log']['max_bytes']),
        log_backup_count=int(raw['log']['backup_count']),
        host_free_path=str(raw.get('host_free_path', 'H:/')),
    )


def _read_windows_credential(target: str) -> str:
    """Read a generic credential blob from Windows Credential Manager."""
    if sys.platform != 'win32':
        raise CredentialError('Windows Credential Manager is unavailable on this platform')
    from ctypes import wintypes

    class FILETIME(ctypes.Structure):
        _fields_ = [('dwLowDateTime', wintypes.DWORD), ('dwHighDateTime', wintypes.DWORD)]

    class CREDENTIALW(ctypes.Structure):
        _fields_ = [
            ('Flags', wintypes.DWORD),
            ('Type', wintypes.DWORD),
            ('TargetName', wintypes.LPWSTR),
            ('Comment', wintypes.LPWSTR),
            ('LastWritten', FILETIME),
            ('CredentialBlobSize', wintypes.DWORD),
            ('CredentialBlob', ctypes.POINTER(ctypes.c_ubyte)),
            ('Persist', wintypes.DWORD),
            ('AttributeCount', wintypes.DWORD),
            ('Attributes', ctypes.c_void_p),
            ('TargetAlias', wintypes.LPWSTR),
            ('UserName', wintypes.LPWSTR),
        ]

    advapi32 = ctypes.windll.advapi32
    advapi32.CredReadW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(CREDENTIALW)),
    ]
    advapi32.CredReadW.restype = wintypes.BOOL
    advapi32.CredFree.argtypes = [ctypes.c_void_p]
    advapi32.CredFree.restype = None
    pointer = ctypes.POINTER(CREDENTIALW)()
    if not advapi32.CredReadW(target, 1, 0, ctypes.byref(pointer)):
        raise CredentialError(
            f'Windows Credential Manager target {target!r} was not found'
        )
    try:
        credential = pointer.contents
        blob = ctypes.string_at(credential.CredentialBlob, credential.CredentialBlobSize)
    finally:
        advapi32.CredFree(pointer)
    if not blob:
        raise CredentialError(f'Windows Credential Manager target {target!r} is empty')
    for encoding in ('utf-16-le', 'utf-8'):
        try:
            value = blob.decode(encoding).strip('\x00\r\n ')
        except UnicodeDecodeError:
            continue
        if value:
            return value
    raise CredentialError(f'Windows Credential Manager target {target!r} is not text')


def load_pat(
    source: str = 'auto',
    *,
    stdin: Optional[io.TextIOBase] = None,
    environ: Optional[dict[str, str]] = None,
    credential_target: str = DEFAULT_CREDENTIAL_TARGET,
    env_var: str = DEFAULT_ENV_VAR,
) -> str:
    env = os.environ if environ is None else environ
    source = source.lower()
    if source not in {'auto', 'credential-manager', 'env', 'stdin'}:
        raise CredentialError(f'unsupported PAT source: {source}')
    input_stream = stdin if stdin is not None else sys.stdin

    def from_credential_manager() -> Optional[str]:
        if sys.platform != 'win32':
            return None
        try:
            return _read_windows_credential(credential_target)
        except CredentialError:
            return None

    def from_env() -> Optional[str]:
        value = (env.get(env_var) or '').strip()
        return value or None

    def from_stdin() -> Optional[str]:
        try:
            if hasattr(input_stream, 'isatty') and input_stream.isatty():
                return None
        except (OSError, ValueError):
            pass
        value = (input_stream.read() or '').strip()
        return value or None

    value: Optional[str] = None
    if source == 'credential-manager':
        value = from_credential_manager()
        if not value:
            raise CredentialError(
                f'Pinned PAT was not found in Windows Credential Manager target {credential_target!r}'
            )
    elif source == 'env':
        value = from_env()
        if not value:
            raise CredentialError(f'{env_var} is not set')
    elif source == 'stdin':
        value = from_stdin()
        if not value:
            raise CredentialError('PAT was not provided on stdin')
    else:
        value = from_credential_manager() or from_env() or from_stdin()
        if not value:
            raise CredentialError(
                'No PAT found in Windows Credential Manager, environment or stdin'
            )
    return value.strip()


def _urllib_transport(method: str, url: str, headers: dict[str, str], data: Optional[bytes], timeout: float):
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(response.status), response.read()
    except urllib.error.HTTPError as exc:
        raise ApiError(int(exc.code), f'GitHub API request failed with HTTP {exc.code}') from None
    except (urllib.error.URLError, OSError) as exc:
        raise ApiError(0, f'GitHub API request failed: {type(exc).__name__}') from None


class GitHubClient:
    """Minimal GitHub Actions self-hosted runner API client.

    The PAT is only placed in the Authorization header. Error messages never
    include headers, response bodies or request payloads.
    """

    def __init__(
        self,
        repo: str,
        pat: str,
        *,
        api_url: str = 'https://api.github.com',
        runner_group_id: int = 1,
        labels: Iterable[str] = ('mjobs-local',),
        work_folder: str = '_work',
        transport: Optional[Callable] = None,
        timeout: float = 30,
    ) -> None:
        if not pat:
            raise CredentialError('empty PAT')
        self.repo = repo
        self._pat = pat
        self.api_url = api_url.rstrip('/')
        self.runner_group_id = runner_group_id
        self.labels = tuple(labels)
        self.work_folder = work_folder
        self._transport = transport or _urllib_transport
        self.timeout = timeout

    def _request(self, method: str, path: str, payload: Optional[dict] = None) -> tuple[int, bytes]:
        url = f'{self.api_url}{path}'
        headers = {
            'Accept': 'application/vnd.github+json',
            'Authorization': f'Bearer {self._pat}',
            'X-GitHub-Api-Version': '2022-11-28',
            'User-Agent': 'mjobs-local-runner-supervisor/1',
        }
        data = None
        if payload is not None:
            data = json.dumps(payload).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        try:
            status, body = self._transport(method, url, headers, data, self.timeout)
        except ApiError:
            raise
        except Exception as exc:
            raise ApiError(0, f'GitHub API request failed: {type(exc).__name__}') from None
        if status >= 400:
            raise ApiError(status, f'GitHub API {method} {path.split("?", 1)[0]} failed with HTTP {status}')
        return status, body

    def generate_jitconfig(self, name: str) -> JitRunner:
        payload = {
            'name': name,
            'runner_group_id': self.runner_group_id,
            'labels': list(self.labels),
            'work_folder': self.work_folder,
        }
        _status, body = self._request(
            'POST',
            f'/repos/{self.repo}/actions/runners/generate-jitconfig',
            payload,
        )
        try:
            data = json.loads(body.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError(0, 'GitHub API JIT response was not valid JSON') from None
        runner = data.get('runner') if isinstance(data, dict) else None
        jit = data.get('encoded_jit_config') if isinstance(data, dict) else None
        if (
            not isinstance(runner, dict)
            or not isinstance(runner.get('id'), int)
            or runner['id'] <= 0
            or not isinstance(jit, str)
            or not jit.strip()
        ):
            raise ApiError(0, 'GitHub API JIT response missing runner id or encoded_jit_config')
        return JitRunner(
            runner_id=int(runner['id']),
            name=str(runner.get('name') or name),
            encoded_jit_config=jit.strip(),
        )

    def list_runners(self) -> list[dict]:
        runners: list[dict] = []
        page = 1
        while page <= 100:
            _status, body = self._request(
                'GET',
                f'/repos/{self.repo}/actions/runners?per_page=100&page={page}',
            )
            try:
                data = json.loads(body.decode('utf-8'))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise ApiError(0, 'GitHub API runners response was not valid JSON') from None
            batch = data.get('runners') if isinstance(data, dict) else None
            if not isinstance(batch, list):
                raise ApiError(0, 'GitHub API runners response missing runners list')
            runners.extend(item for item in batch if isinstance(item, dict))
            total = data.get('total_count')
            if len(batch) < 100 or (isinstance(total, int) and len(runners) >= total):
                break
            page += 1
        return runners

    def delete_runner(self, runner_id: int) -> bool:
        if not isinstance(runner_id, int) or runner_id <= 0:
            raise ValueError('invalid runner id')
        try:
            self._request('DELETE', f'/repos/{self.repo}/actions/runners/{runner_id}')
            return True
        except ApiError as exc:
            if exc.status in (404, 422):
                return False
            raise


def reconcile_offline_runners(
    api: GitHubClient,
    *,
    runner_prefix: str,
    active_names: Iterable[str] = (),
    logger: Optional[SafeLogger] = None,
) -> list[dict]:
    """Delete only offline runners whose name starts with the local prefix."""
    active = set(active_names)
    deleted: list[dict] = []
    try:
        runners = api.list_runners()
    except Exception as exc:
        if logger is not None:
            logger.warning(f'offline runner reconcile listing failed: {type(exc).__name__}')
        return deleted
    for runner in runners:
        name = str(runner.get('name') or '')
        runner_id = runner.get('id')
        if not name.startswith(runner_prefix) or name in active:
            continue
        if str(runner.get('status') or '').lower() != 'offline':
            continue
        if not isinstance(runner_id, int) or runner_id <= 0:
            continue
        try:
            api.delete_runner(runner_id)
            deleted.append(runner)
            if logger is not None:
                logger.info(f'reconciled offline runner id={runner_id} name={name}')
        except Exception as exc:
            if logger is not None:
                logger.warning(
                    f'failed to remove offline runner id={runner_id} name={name}: {type(exc).__name__}'
                )
    return deleted


def _parse_du_kb(output: str) -> Optional[int]:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if not lines:
        return None
    try:
        return int(lines[-1].split()[0]) * 1024
    except (ValueError, IndexError):
        return None


def _parse_df_available_bytes(output: str) -> Optional[int]:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if len(lines) < 2:
        return None
    fields = lines[-1].split()
    if len(fields) < 4:
        return None
    try:
        return int(fields[3]) * 1024
    except ValueError:
        return None


def build_container_args(
    config: Config,
    *,
    name: str,
    volume: str,
    slot: int,
    nonce: str,
) -> list[str]:
    """Build the exact attached ``docker run`` argument list (no secrets)."""
    profile = config.profile
    if not name.startswith(config.runner_prefix) or not re.fullmatch(r'[A-Za-z0-9_.-]+', name):
        raise ConfigError('invalid runner container name')
    if not volume.startswith('mjobs-ws-') or not re.fullmatch(r'[A-Za-z0-9_.-]+', volume):
        raise ConfigError('invalid runner workspace volume name')
    if not re.fullmatch(r'[A-Za-z0-9]+', nonce):
        raise ConfigError('invalid runner nonce')
    args = [
        'run',
        '-i',
        '--rm',
        '--init',
        '--pull=never',
        '--name',
        name,
        '--label',
        'mjobs.runner=1',
        '--label',
        f'mjobs.runner.slot={slot}',
        '--label',
        f'mjobs.runner.nonce={nonce}',
        '--read-only',
        '--cap-drop=ALL',
        '--security-opt',
        'no-new-privileges:true',
        '--user=1001:1001',
        f'--cpus={profile.cpus}',
        f'--memory={profile.memory}',
        f'--memory-swap={profile.memory_swap}',
        f'--pids-limit={profile.pids_limit}',
        f'--shm-size={profile.shm_size}',
        '--ulimit',
        f'nofile={profile.ulimit_nofile}',
        '--ulimit',
        'core=0',
        '--stop-timeout=30',
        '--log-driver',
        profile.log_driver,
        '--log-opt',
        f'max-size={profile.log_max_size}',
        '--log-opt',
        f'max-file={profile.log_max_file}',
        '--mount',
        f'type=volume,source={volume},destination=/var/lib/mjobs-runner',
        '--network',
        config.internal_network,
        '--add-host',
        'host.docker.internal:127.0.0.1',
        '--add-host',
        'gateway.docker.internal:127.0.0.1',
    ]
    for tmpfs in profile.tmpfs:
        args.extend(['--tmpfs', tmpfs])
    for key in sorted(config.container_env):
        args.extend(['--env', f'{key}={config.container_env[key]}'])
    args.append(config.image)
    return args


class DockerRuntime:
    """Thin, non-secret Docker CLI wrapper used by the supervisor."""

    def __init__(
        self,
        docker: str = 'docker',
        *,
        runner_prefix: str = 'mjobs-local-',
        volume_prefix: str = 'mjobs-ws-',
        logger: Optional[SafeLogger] = None,
    ) -> None:
        self.docker = docker
        self.runner_prefix = runner_prefix
        self.volume_prefix = volume_prefix
        self.logger = logger

    def _run(self, args: list[str], *, timeout: float = 30, check: bool = False) -> subprocess.CompletedProcess:
        try:
            result = subprocess.run(
                [self.docker, *args],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SupervisorError(f'docker {" ".join(args[:2])} failed: {type(exc).__name__}') from None
        if check and result.returncode != 0:
            raise SupervisorError(
                f'docker {args[0] if args else "command"} failed with exit {result.returncode}'
            )
        return result

    def _require_runner_name(self, name: str) -> None:
        if not name.startswith(self.runner_prefix) or not re.fullmatch(r'[A-Za-z0-9_.-]+', name):
            raise SupervisorError(f'refusing docker operation on non-local runner name: {name!r}')

    def _require_volume_name(self, name: str) -> None:
        if not name.startswith(self.volume_prefix) or not re.fullmatch(r'[A-Za-z0-9_.-]+', name):
            raise SupervisorError(f'refusing docker operation on unexpected volume: {name!r}')

    def preflight(self, image: str, internal_network: str, proxy_container: str) -> None:
        self._run(['image', 'inspect', image], check=True)
        network = self._run([
            'network', 'inspect', internal_network,
            '--format', '{{.Internal}}',
        ], check=True)
        if network.stdout.strip().lower() != 'true':
            raise SupervisorError(
                f'refusing launch: network {internal_network} is not internal'
            )
        proxy = self._run([
            'inspect', '--format', '{{.State.Running}}', proxy_container,
        ], check=True)
        if proxy.stdout.strip().lower() != 'true':
            raise SupervisorError(
                f'refusing launch: egress proxy container {proxy_container} is not running'
            )

    def create_volume(self, name: str, *, slot: int, nonce: str) -> None:
        self._require_volume_name(name)
        self._run([
            'volume', 'create',
            '--label', 'mjobs.runner=1',
            '--label', f'mjobs.runner.slot={slot}',
            '--label', f'mjobs.runner.nonce={nonce}',
            name,
        ], check=True)

    def start_container(self, args: list[str], jit_config: str):
        """Start attached container; JIT goes only to stdin, never argv/env."""
        if args[:1] != ['run'] or '-d' in args:
            raise SupervisorError('runner container must be started attached with docker run -i')
        try:
            process = subprocess.Popen(
                [self.docker, *args],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
        except OSError as exc:
            raise SupervisorError(f'could not start runner container: {type(exc).__name__}') from None
        if process.stdin is None:
            process.kill()
            raise SupervisorError('runner container stdin pipe unavailable')
        try:
            process.stdin.write(jit_config.encode('utf-8'))
            process.stdin.write(b'\n')
            process.stdin.flush()
        except (BrokenPipeError, OSError):
            process.kill()
            raise SupervisorError('runner container exited before reading JIT stdin') from None
        finally:
            try:
                process.stdin.close()
            except OSError:
                pass
        return process

    def measure_workspace_bytes(self, container_name: str) -> Optional[int]:
        self._require_runner_name(container_name)
        result = self._run([
            'exec', container_name, 'du', '-sk', '/var/lib/mjobs-runner',
        ], timeout=20)
        if result.returncode != 0:
            return None
        return _parse_du_kb(result.stdout)

    def measure_vm_free_bytes(self, container_name: str) -> Optional[int]:
        """Measure free space inside the Docker VM via the running container."""
        self._require_runner_name(container_name)
        result = self._run([
            'exec', container_name, 'df', '-Pk', '/var/lib/mjobs-runner',
        ], timeout=20)
        if result.returncode != 0:
            return None
        return _parse_df_available_bytes(result.stdout)

    def measure_vm_free_bytes_prelaunch(self, image: str) -> Optional[int]:
        """Measure Docker VM filesystem space using a read-only throwaway df container."""
        result = self._run([
            'run', '--rm', '--pull=never', '--network', 'none',
            '--read-only', '--cap-drop=ALL',
            '--security-opt', 'no-new-privileges:true',
            '--entrypoint', '/bin/df', image, '-Pk', '/',
        ], timeout=30)
        if result.returncode != 0:
            return None
        return _parse_df_available_bytes(result.stdout)

    def host_free_bytes(self, path: str = 'H:/') -> Optional[int]:
        try:
            return int(shutil.disk_usage(path).free)
        except OSError:
            return None

    def stop_container(self, container_name: str, timeout: int = 30) -> None:
        self._require_runner_name(container_name)
        self._run(['stop', '-t', str(timeout), container_name], timeout=timeout + 15)

    def kill_container(self, container_name: str) -> None:
        self._require_runner_name(container_name)
        self._run(['kill', container_name], timeout=15)
        self._run(['rm', '-f', container_name], timeout=15)

    def remove_volume(self, volume_name: str) -> None:
        self._require_volume_name(volume_name)
        self._run(['volume', 'rm', volume_name], timeout=20)


def watchdog_action(
    *,
    status: str,
    busy: bool,
    age_seconds: float,
    idle_for: Optional[float],
    busy_for: Optional[float],
    watchdog: WatchdogConfig,
) -> Optional[str]:
    """Return a recycle reason or None for one active runner observation."""
    normalized = status.lower()
    if busy:
        if busy_for is not None and busy_for >= watchdog.busy_max_seconds:
            return 'busy-timeout'
        return None
    if normalized == 'online':
        if idle_for is not None and idle_for >= watchdog.idle_ttl_seconds:
            return 'idle-ttl'
        return None
    if age_seconds >= watchdog.startup_timeout_seconds:
        return 'startup-timeout'
    return None


class Supervisor:
    def __init__(
        self,
        config: Config,
        pat: str,
        *,
        api: Optional[GitHubClient] = None,
        runtime: Optional[DockerRuntime] = None,
        logger: Optional[SafeLogger] = None,
        log_path: Optional[Path] = None,
        log_stream: Optional[io.TextIOBase] = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        nonce_factory: Optional[Callable[[], str]] = None,
    ) -> None:
        if not pat:
            raise CredentialError('empty PAT')
        self.config = config
        self._redactor = Redactor()
        self._redactor.add(pat)
        self.logger = logger or SafeLogger(
            self._redactor,
            log_path=log_path,
            max_bytes=config.log_max_bytes,
            backup_count=config.log_backup_count,
            stream=log_stream,
        )
        self.api = api or GitHubClient(
            config.repo,
            pat,
            runner_group_id=config.runner_group_id,
            labels=config.labels,
            work_folder=config.work_folder,
        )
        self.runtime = runtime or DockerRuntime(
            runner_prefix=config.runner_prefix,
            logger=self.logger,
        )
        self._clock = clock
        self._sleep = sleep
        self._nonce_factory = nonce_factory or (lambda: secrets.token_hex(6))
        self.active: dict[str, ActiveRunner] = {}
        self.stop_requested = False
        self._last_reconcile = 0.0
        self._launch_counter = 0

    def request_stop(self, *_args) -> None:
        self.stop_requested = True
        self.logger.info('stop requested; draining supervisor without new launches')

    def _new_identity(self, slot: int) -> tuple[str, str, str]:
        nonce = str(self._nonce_factory())
        if not re.fullmatch(r'[A-Za-z0-9]+', nonce):
            raise SupervisorError('nonce factory returned invalid characters')
        name = f'{self.config.runner_prefix}{slot}-{nonce}'
        volume = f'mjobs-ws-{slot}-{nonce}'
        return name, volume, nonce

    def _free_check(self) -> bool:
        vm_free = self.runtime.measure_vm_free_bytes_prelaunch(self.config.image)
        if vm_free is None:
            self.logger.alert(
                'Docker VM free-space measurement unavailable; refusing launch (fail closed)'
            )
            return False
        if vm_free < self.config.watchdog.vm_free_floor_bytes:
            self.logger.alert(
                f'Docker VM free space {vm_free} bytes is below floor '
                f'{self.config.watchdog.vm_free_floor_bytes}; refusing launch'
            )
            return False
        host_free = self.runtime.host_free_bytes(self.config.host_free_path)
        if host_free is None:
            self.logger.alert(
                f'host free-space measurement unavailable on {self.config.host_free_path}; '
                'refusing launch (fail closed)'
            )
            return False
        if host_free < self.config.watchdog.host_free_floor_bytes:
            self.logger.alert(
                f'host free space {host_free} bytes on {self.config.host_free_path} is below floor '
                f'{self.config.watchdog.host_free_floor_bytes}; refusing launch'
            )
            return False
        return True

    def _cleanup_runner(self, active: ActiveRunner, *, reason: str, kill: bool = False) -> None:
        if kill:
            try:
                self.runtime.kill_container(active.name)
            except Exception as exc:
                self.logger.warning(
                    f'kill_container failed for {active.name}: {type(exc).__name__}'
                )
        process = active.process
        if kill and hasattr(process, 'poll') and process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass
        try:
            self.runtime.remove_volume(active.volume)
        except Exception as exc:
            self.logger.warning(f'remove_volume failed for {active.name}: {type(exc).__name__}')
        try:
            self.api.delete_runner(active.runner_id)
        except Exception as exc:
            self.logger.warning(
                f'delete_runner failed for id={active.runner_id}: {type(exc).__name__}'
            )
        self.active.pop(active.name, None)
        self.logger.info(f'cleaned name={active.name} runner_id={active.runner_id} reason={reason}')

    def launch_slot(self, slot: int, *, checked_free: bool = False) -> bool:
        if self.stop_requested:
            return False
        if not checked_free and not self._free_check():
            return False
        name, volume, nonce = self._new_identity(slot)
        if name in self.active:
            raise SupervisorError('generated duplicate runner name')
        jit_runner: Optional[JitRunner] = None
        volume_created = False
        try:
            jit_runner = self.api.generate_jitconfig(name)
            if not jit_runner.name.startswith(self.config.runner_prefix):
                raise SupervisorError('JIT API returned a runner name outside the mjobs-local-* prefix')
            self._redactor.add(jit_runner.encoded_jit_config)
            self.runtime.create_volume(volume, slot=slot, nonce=nonce)
            volume_created = True
            args = build_container_args(
                self.config,
                name=name,
                volume=volume,
                slot=slot,
                nonce=nonce,
            )
            process = self.runtime.start_container(args, jit_runner.encoded_jit_config)
            now = self._clock()
            self.active[name] = ActiveRunner(
                slot=slot,
                name=name,
                volume=volume,
                runner_id=jit_runner.runner_id,
                runner_name=jit_runner.name,
                process=process,
                started_at=now,
                last_api_check=now - self.config.watchdog.api_reconcile_interval_seconds,
            )
            self._launch_counter += 1
            self.logger.info(
                f'launched name={name} runner_id={jit_runner.runner_id} slot={slot} '
                f'cpus={self.config.profile.cpus}'
            )
            return True
        except Exception as exc:
            self.logger.alert(f'launch failed for slot={slot}: {type(exc).__name__}')
            if jit_runner is not None:
                try:
                    self.api.delete_runner(jit_runner.runner_id)
                except Exception:
                    pass
            if volume_created:
                try:
                    self.runtime.remove_volume(volume)
                except Exception:
                    pass
            return False
        finally:
            if jit_runner is not None:
                self._redactor.discard(jit_runner.encoded_jit_config)

    def _fill_slots(self) -> None:
        occupied = {active.slot for active in self.active.values()}
        free_checked = False
        for slot in range(1, self.config.profile.slots + 1):
            if slot in occupied or self.stop_requested:
                continue
            if not free_checked:
                if not self._free_check():
                    return
                free_checked = True
            if not self.launch_slot(slot, checked_free=True):
                continue

    def _reap_and_watch(self) -> None:
        now = self._clock()
        for active in list(self.active.values()):
            code = active.process.poll()
            if code is not None:
                self.logger.info(
                    f'runner exited name={active.name} code={code}'
                )
                self._cleanup_runner(active, reason='container-exit')
        for active in list(self.active.values()):
            try:
                used = self.runtime.measure_workspace_bytes(active.name)
            except Exception as exc:
                used = None
                self.logger.warning(
                    f'workspace measurement failed for {active.name}: {type(exc).__name__}'
                )
            if used is not None and used > self.config.watchdog.workspace_hard_limit_bytes:
                self.logger.alert(
                    f'workspace disk limit exceeded name={active.name} used={used} '
                    f'limit={self.config.watchdog.workspace_hard_limit_bytes}; killing runner'
                )
                self._cleanup_runner(active, reason='workspace-hard-limit', kill=True)
                continue
            try:
                vm_free = self.runtime.measure_vm_free_bytes(active.name)
            except Exception:
                vm_free = None
            try:
                host_free = self.runtime.host_free_bytes(self.config.host_free_path)
            except Exception:
                host_free = None
            low_or_unknown = (
                vm_free is None
                or vm_free < self.config.watchdog.vm_free_floor_bytes
                or host_free is None
                or host_free < self.config.watchdog.host_free_floor_bytes
            )
            if low_or_unknown:
                last = active.last_disk_alert
                if last is None or now - last >= self.config.watchdog.poll_interval_seconds:
                    if vm_free is None:
                        self.logger.alert(
                            f'Docker VM free-space measurement unavailable during run name={active.name}'
                        )
                    elif vm_free < self.config.watchdog.vm_free_floor_bytes:
                        self.logger.alert(
                            f'Docker VM free space low during run name={active.name} '
                            f'free={vm_free} floor={self.config.watchdog.vm_free_floor_bytes}'
                        )
                    if host_free is None:
                        self.logger.alert(
                            f'host free-space measurement unavailable during run name={active.name} '
                            f'path={self.config.host_free_path}'
                        )
                    elif host_free < self.config.watchdog.host_free_floor_bytes:
                        self.logger.alert(
                            f'host free space low during run name={active.name} '
                            f'free={host_free} floor={self.config.watchdog.host_free_floor_bytes}'
                        )
                    active.last_disk_alert = now

        if not self.active:
            return
        due = [
            active for active in self.active.values()
            if now - active.last_api_check >= self.config.watchdog.api_reconcile_interval_seconds
        ]
        if not due:
            return
        try:
            runners = self.api.list_runners()
        except Exception as exc:
            self.logger.warning(f'runner status poll failed: {type(exc).__name__}')
            return
        by_id = {
            item.get('id'): item for item in runners if isinstance(item.get('id'), int)
        }
        for active in list(due):
            if active.name not in self.active:
                continue
            item = by_id.get(active.runner_id)
            if item is None:
                status = 'missing'
                busy = False
            else:
                status = str(item.get('status') or '')
                busy = bool(item.get('busy'))
            if status.lower() == 'online' and busy:
                if active.busy_since is None:
                    active.busy_since = now
                active.idle_since = None
            elif status.lower() == 'online':
                if active.idle_since is None:
                    active.idle_since = now
                active.busy_since = None
            else:
                active.idle_since = None
                active.busy_since = None
            active.last_status = status
            active.last_api_check = now
            reason = watchdog_action(
                status=status,
                busy=busy,
                age_seconds=now - active.started_at,
                idle_for=None if active.idle_since is None else now - active.idle_since,
                busy_for=None if active.busy_since is None else now - active.busy_since,
                watchdog=self.config.watchdog,
            )
            if reason:
                self.logger.warning(f'recycling runner name={active.name} reason={reason}')
                self._cleanup_runner(active, reason=reason, kill=True)

    def _maybe_reconcile(self) -> None:
        now = self._clock()
        if now - self._last_reconcile < self.config.watchdog.api_reconcile_interval_seconds:
            return
        self._last_reconcile = now
        reconcile_offline_runners(
            self.api,
            runner_prefix=self.config.runner_prefix,
            active_names={active.runner_name for active in self.active.values()},
            logger=self.logger,
        )

    def shutdown(self) -> None:
        self.stop_requested = True
        for active in list(self.active.values()):
            self.logger.info(f'stopping runner name={active.name} runner_id={active.runner_id}')
            try:
                self.runtime.stop_container(active.name, timeout=30)
            except Exception as exc:
                self.logger.warning(
                    f'stop_container failed for {active.name}: {type(exc).__name__}'
                )
                try:
                    self.runtime.kill_container(active.name)
                except Exception as kill_exc:
                    self.logger.warning(
                        f'kill_container fallback failed for {active.name}: {type(kill_exc).__name__}'
                    )
            self._cleanup_runner(active, reason='supervisor-stop')
        reconcile_offline_runners(
            self.api,
            runner_prefix=self.config.runner_prefix,
            active_names=(),
            logger=self.logger,
        )

    def run(self, *, max_cycles: Optional[int] = None) -> int:
        cycles = 0
        try:
            self.runtime.preflight(
                self.config.image,
                self.config.internal_network,
                self.config.proxy_container,
            )
            reconcile_offline_runners(
                self.api,
                runner_prefix=self.config.runner_prefix,
                active_names=(),
                logger=self.logger,
            )
            self._last_reconcile = self._clock()
            install_signal_handlers(self)
            while not self.stop_requested:
                self._reap_and_watch()
                self._maybe_reconcile()
                self._fill_slots()
                cycles += 1
                if max_cycles is not None and cycles >= max_cycles:
                    break
                if self.stop_requested:
                    break
                self._sleep(self.config.watchdog.poll_interval_seconds)
            return 0
        except KeyboardInterrupt:
            self.logger.info('keyboard interrupt received')
            return 0
        except Exception as exc:
            self.logger.error(f'supervisor failed: {type(exc).__name__}')
            return 1
        finally:
            try:
                self.shutdown()
            except Exception as exc:
                self.logger.error(f'shutdown failed: {type(exc).__name__}')


def install_signal_handlers(supervisor: Supervisor) -> None:
    try:
        signal.signal(signal.SIGINT, supervisor.request_stop)
    except (ValueError, OSError):
        pass
    if hasattr(signal, 'SIGTERM'):
        try:
            signal.signal(signal.SIGTERM, supervisor.request_stop)
        except (ValueError, OSError):
            pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=DEFAULT_CONFIG)
    parser.add_argument(
        '--profile',
        choices=('stage1_single', 'stage1_dual'),
        help='Stage 1 single (default, --cpus=2) or dual (--cpus=3 x 2)',
    )
    parser.add_argument('--slots', type=int, choices=(1, 2), help='1 (default) or 2')
    parser.add_argument(
        '--pat-source',
        choices=('auto', 'credential-manager', 'env', 'stdin'),
        default='auto',
    )
    parser.add_argument('--credential-target', default=DEFAULT_CREDENTIAL_TARGET)
    parser.add_argument('--log-file', type=Path)
    parser.add_argument('--image', help='override local image tag (default from config)')
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        config = load_config(args.config, profile=args.profile, slots=args.slots)
        if args.image:
            from dataclasses import replace
            config = replace(config, image=args.image)
        pat = load_pat(args.pat_source, credential_target=args.credential_target)
    except Exception as exc:
        print(f'Local runner supervisor preflight failed: {exc}', file=sys.stderr)
        return 2
    supervisor = Supervisor(config, pat, log_path=args.log_file)
    return supervisor.run()


if __name__ == '__main__':
    raise SystemExit(main())
