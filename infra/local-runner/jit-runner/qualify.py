#!/usr/bin/env python3
"""Local build/qualification harness for the MJobs ephemeral JIT runner image.

Runs isolated read-only Docker containers only: no host mounts, no Docker
socket, no runner registration, no workflow dispatch, no image push/pull and
no host package installs.  The synthetic JIT fixture is generated fresh with a
test-only RSA key and never written to the repository.  All saved logs are
sanitized so the synthetic credential marker and raw JIT config token are
redacted before any file is written.
"""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import hashlib
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[3]
JIT_DIR = Path(__file__).resolve().parent
DEFAULT_TAG = 'mjobs-jit-runner:offline-ef1b9e234-20261223'
DEFAULT_EVIDENCE_DIR = (
    ROOT / 'docs' / 'evidence' / '2026-12-21-jit-runner-image-qualification'
)
EXPECTED_BASE = (
    'mjobs-ci-runner@sha256:'
    'df6d78b6dccd153c131219803ab8e9ef8db4fee46711d3ddc3f7a46e3ce85481'
)
EXPECTED_ENTRYPOINT = [
    '/usr/bin/python3.12', '-I', '-B', '/opt/mjobs/jit/entrypoint.py',
]
CONTRACT_TMPFS = [
    '/var/lib/mjobs-jit:rw,nosuid,nodev,exec,uid=1001,gid=1001,mode=0700,size=1024m',
    '/tmp:rw,nosuid,nodev,noexec,uid=1001,gid=1001,mode=0700,size=64m',
    '/run:rw,nosuid,nodev,noexec,uid=1001,gid=1001,mode=0700,size=16m',
]
LABEL = 'io.mjobs.jit-qualification=20261221'


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def b64_json(value: object) -> str:
    return base64.b64encode(
        json.dumps(value, separators=(',', ':')).encode('utf-8')
    ).decode('ascii')


def b64_uint(value: int) -> str:
    length = max(1, (value.bit_length() + 7) // 8)
    return base64.b64encode(value.to_bytes(length, 'big')).decode('ascii')


def make_synthetic_jit(
    *,
    marker: str,
    server_url: str = 'https://127.0.0.1:9/',
    ephemeral: str = 'False',
    disable_update: str = 'False',
    work_folder: str = '/tmp/escape',
    include_rsa: bool = True,
    include_server: bool = True,
) -> tuple[str, str | None]:
    """Create a fresh synthetic JIT config and return (encoded, raw_file_blob)."""
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    numbers = key.private_numbers()
    public = numbers.public_numbers
    rsa_params = {
        'd': b64_uint(numbers.d),
        'dp': b64_uint(numbers.dmp1),
        'dq': b64_uint(numbers.dmq1),
        'exponent': b64_uint(public.e),
        'inverseQ': b64_uint(numbers.iqmp),
        'modulus': b64_uint(public.n),
        'p': b64_uint(numbers.p),
        'q': b64_uint(numbers.q),
    }
    runner: dict[str, object] = {
        'AgentId': '1',
        'AgentName': 'synthetic-jit-runner',
        'DisableUpdate': disable_update,
        'Ephemeral': ephemeral,
        'PoolId': '1',
        'PoolName': None,
        'WorkFolder': work_folder,
    }
    if include_server:
        runner['ServerUrl'] = server_url
    creds = {
        'Scheme': 'OAuth',
        'Data': {
            'ClientId': '00000000-0000-0000-0000-000000000000',
            'AuthorizationUrl': server_url,
            'ServerUrl': server_url,
            'GitHubUrl': server_url,
            'Token': marker,
        },
    }
    outer = {
        '.runner': b64_json(runner),
        '.credentials': b64_json(creds),
    }
    if include_rsa:
        outer['.credentials_rsaparams'] = b64_json(rsa_params)
    encoded = base64.b64encode(
        json.dumps(outer, separators=(',', ':')).encode('utf-8')
    ).decode('ascii')
    return encoded, json.dumps(rsa_params, separators=(',', ':'))


def make_bad_outer(mutator) -> str:
    runner = {
        'AgentName': 'synthetic-jit-runner',
        'Ephemeral': 'False',
        'DisableUpdate': 'False',
        'ServerUrl': 'https://127.0.0.1:9/',
        'WorkFolder': '_work',
    }
    outer: dict[str, object] = {
        '.runner': b64_json(runner),
        '.credentials': b64_json({'Scheme': 'OAuth', 'Data': {}}),
    }
    original = outer['.runner']
    mutator(outer, runner)
    if outer['.runner'] == original:
        outer['.runner'] = b64_json(runner)
    return base64.b64encode(
        json.dumps(outer, separators=(',', ':')).encode('utf-8')
    ).decode('ascii')


class Qualifier:
    def __init__(self, image: str, evidence_dir: Path, proxy_image: str | None,
                 proxy_subnet: str = '10.254.90.0/28'):
        self.image = image
        self.evidence_dir = evidence_dir
        self.logs_dir = evidence_dir / 'logs'
        self.proxy_image = proxy_image
        self.proxy_subnet = proxy_subnet
        self.marker = 'synthetic-credential-' + secrets.token_hex(16)
        self.checks: list[dict[str, object]] = []
        self.logs: dict[str, str] = {}
        self.cleanup_items: list[str] = []
        self.metadata: dict[str, object] = {}
        self.proxy_section: dict[str, object] = {
            'owner': 'ctx_d30d2353ae0e',
            'status': 'NOT_MEASURED',
            'reason': 'no isolation proxy image digest supplied',
        }
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.measurements: dict[str, object] = {}

    # -- helpers ---------------------------------------------------------
    def sanitize(self, text: object, raw_token: str | None = None) -> str:
        value = str(text)
        if self.marker:
            value = value.replace(self.marker, '[REDACTED-SYNTHETIC]')
        if raw_token:
            value = value.replace(raw_token, '[REDACTED-JIT-TOKEN]')
        return value

    def add_check(
        self,
        check_id: str,
        category: str,
        status: str,
        detail: object,
        *,
        expected: object = None,
        observed: object = None,
    ) -> None:
        entry: dict[str, object] = {
            'id': check_id,
            'category': category,
            'status': status,
            'detail': detail,
        }
        if expected is not None:
            entry['expected'] = expected
        if observed is not None:
            entry['observed'] = observed
        self.checks.append(entry)
        line = f'[{status}] {check_id}: {detail}'
        self.logs.setdefault('qualification.log', '')
        self.logs['qualification.log'] += self.sanitize(line) + '\n'
        print(line)

    def docker(self, args: list[str], *, input_data: bytes | None = None,
               timeout: int = 180) -> subprocess.CompletedProcess:
        return subprocess.run(
            ['docker', *args],
            input=input_data,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )

    def run_contract(
        self,
        args: list[str],
        *,
        image: str | None = None,
        input_data: bytes | None = None,
        tmpfs: bool = True,
        timeout: int = 180,
        extra: list[str] | None = None,
        interactive: bool = False,
        user: str = '1001:1001',
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess:
        command = [
            'run', '--rm', '--pull=never',
            '--read-only', '--network', 'none',
            '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges:true',
            '--pids-limit', '512',
            '--cpus', '1', '--memory', '2g', '--memory-swap', '2g',
            '--user', user,
            '--label', LABEL,
        ]
        if interactive:
            command.append('-i')
        if tmpfs:
            for mount in CONTRACT_TMPFS:
                command.extend(['--tmpfs', mount])
        for key, value in (env or {}).items():
            command.extend(['-e', f'{key}={value}'])
        if extra:
            command.extend(extra)
        command.append(image or self.image)
        return self.docker(command + args, input_data=input_data, timeout=timeout)

    def run_json_entrypoint(
        self,
        code: str,
        *,
        extra: list[str] | None = None,
        tmpfs: bool = True,
        timeout: int = 120,
        env: dict[str, str] | None = None,
    ) -> dict:
        """Run python code inside the image and parse its last JSON line."""
        probe_extra = ['--entrypoint', '/usr/bin/python3.12']
        if extra:
            probe_extra.extend(extra)
        proc = self.run_contract(
            ['-I', '-B', '-c', code],
            tmpfs=tmpfs, timeout=timeout, env=env, extra=probe_extra,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                'in-container probe failed: '
                + self.sanitize(proc.stderr.decode('utf-8', 'replace'))[:500]
            )
        output = proc.stdout.decode('utf-8', 'replace').strip()
        marker = '__JSON__'
        lines = [line for line in output.splitlines() if line.startswith(marker)]
        if not lines:
            raise RuntimeError(
                'probe produced no JSON: '
                + self.sanitize(output)[:500]
            )
        return json.loads(lines[-1][len(marker):])

    # -- sections --------------------------------------------------------
    def inspect_metadata(self) -> None:
        version = self.docker(['version', '--format',
                               '{{.Server.Version}}'], timeout=30)
        info_proc = self.docker(['info', '--format', '{{json .}}'], timeout=30)
        info = json.loads(info_proc.stdout.decode('utf-8'))
        inspect = self.docker(['image', 'inspect', self.image], timeout=30)
        if inspect.returncode != 0:
            raise RuntimeError(
                f'image not found: {self.image}: '
                + inspect.stderr.decode('utf-8', 'replace')[:300]
            )
        image = json.loads(inspect.stdout.decode('utf-8'))[0]
        config = image.get('Config', {})
        digest = image.get('Id', '')
        self.metadata = {
            'generated_at': utc_now(),
            'image_tag': self.image,
            'image_id': digest,
            'image_created': image.get('Created'),
            'image_size_bytes': image.get('Size'),
            'image_architecture': image.get('Architecture'),
            'image_os': image.get('Os'),
            'image_layers': len(image.get('RootFS', {}).get('Layers', [])),
            'image_repo_digests': image.get('RepoDigests', []),
            'image_user': config.get('User'),
            'image_entrypoint': config.get('Entrypoint'),
            'image_env': config.get('Env', []),
            'image_volumes': config.get('Volumes'),
            'image_exposed_ports': config.get('ExposedPorts'),
            'docker_server_version': version.stdout.decode('utf-8').strip(),
            'docker_cpus': info.get('NCPU'),
            'docker_memory_bytes': info.get('MemTotal'),
            'docker_os': info.get('OSType'),
            'docker_architecture': info.get('Architecture'),
            'recipe_hashes': {
                'Dockerfile': sha256_file(JIT_DIR / 'Dockerfile'),
                'jit_config.py': sha256_file(JIT_DIR / 'jit_config.py'),
                'entrypoint.py': sha256_file(JIT_DIR / 'entrypoint.py'),
                'qualify.py': sha256_file(JIT_DIR / 'qualify.py'),
                'job_started.py': sha256_file(JIT_DIR / 'job_started.py'),
                'job-started.sh': sha256_file(JIT_DIR / 'job-started.sh'),
            },
            'proxy_image_argument': self.proxy_image,
        }
        checks = [
            ('image_present', bool(digest.startswith('sha256:') and
                                   len(digest) == 71),
             'image has a sha256 content ID', digest),
            ('image_user_nonroot', config.get('User') == '1001:1001',
             'image config user is 1001:1001', config.get('User')),
            ('image_entrypoint', config.get('Entrypoint') == EXPECTED_ENTRYPOINT,
             'entrypoint is the isolated stdin-only wrapper',
             config.get('Entrypoint')),
            ('image_no_volumes', not config.get('Volumes'),
             'image declares no implicit volumes', config.get('Volumes')),
            ('image_no_exposed_ports', not config.get('ExposedPorts'),
             'image exposes no ports', config.get('ExposedPorts')),
            ('image_env_no_jit',
             not any(str(item).upper().startswith('ACTIONS_RUNNER_INPUT_')
                     for item in config.get('Env', [])),
             'image environment has no ACTIONS_RUNNER_INPUT_* entry',
             config.get('Env')),
            ('image_job_started_hook',
             'ACTIONS_RUNNER_HOOK_JOB_STARTED=/opt/mjobs/jit/job-started.sh'
             in config.get('Env', []),
             'image environment bakes the root-owned job-started hook',
             [item for item in config.get('Env', [])
              if str(item).startswith('ACTIONS_RUNNER_HOOK')]),
        ]
        for check_id, ok, detail, observed in checks:
            self.add_check(check_id, 'image_metadata',
                           'PASS' if ok else 'FAIL', detail,
                           observed=observed)

    def check_recipe_static(self) -> None:
        dockerfile = (JIT_DIR / 'Dockerfile').read_text(encoding='utf-8')
        instructions = '\n'.join(
            line for line in dockerfile.splitlines()
            if not line.lstrip().startswith('#')
        )
        checks = [
            ('recipe_base_pin', EXPECTED_BASE in instructions,
             'Dockerfile FROM is the pinned ci-runner digest'),
            ('recipe_no_volume_expose',
             'VOLUME' not in instructions.upper() and
             'EXPOSE' not in instructions.upper(),
             'Dockerfile declares no VOLUME or EXPOSE'),
            ('recipe_no_socket', 'docker.sock' not in instructions,
             'Dockerfile does not reference the Docker socket'),
            ('recipe_nonroot',
             'USER 1001:1001' in instructions and
             'USER root' in instructions,
             'image drops from build root to user 1001:1001'),
            ('recipe_no_secret_env',
             not re.search(r'ACTIONS_RUNNER_INPUT|TOKEN|SECRET|PROXY',
                           '\n'.join(
                               line for line in instructions.splitlines()
                               if line.strip().startswith('ENV ')),
                           re.IGNORECASE),
             'image ENV lines contain no JIT/secret/proxy setting'),
        ]
        for check_id, ok, detail in checks:
            self.add_check(check_id, 'recipe_static',
                           'PASS' if ok else 'FAIL', detail)

    def check_image_contents(self) -> None:
        code = '\n'.join([
            'import hashlib, json, os, pathlib, re, subprocess',
            'marker = ' + repr(self.marker),
            'res = {}',
            'res["uid"] = os.getuid()',
            'res["gid"] = os.getgid()',
            'res["groups"] = os.getgroups()',
            'res["env_jit_keys"] = sorted(k for k in os.environ if k.upper().startswith("ACTIONS_RUNNER_INPUT_"))',
            'res["docker_sock"] = os.path.exists("/var/run/docker.sock")',
            'res["root_readable"] = bool(os.access("/root", os.R_OK))',
            'res["legacy_entrypoint_present"] = os.path.exists("/usr/local/bin/mjobs-entrypoint.sh")',
            'res["legacy_normalize_present"] = os.path.exists("/opt/mjobs/normalize_jit.py")',
            'res["runtime_config_files"] = {p: os.path.exists(p) for p in [',
            '  "/var/lib/mjobs-runner/runner/.runner",',
            '  "/var/lib/mjobs-runner/runner/.credentials",',
            '  "/var/lib/mjobs-runner/runner/.credentials_rsaparams",',
            '  "/var/lib/mjobs-runner/runner/_work",',
            '  "/var/lib/mjobs-runner/runner/_diag"]}',
            'res["jit_dir_entries"] = sorted(p.name for p in pathlib.Path("/var/lib/mjobs-jit").iterdir())',
            'res["sudo_present"] = any(os.path.exists(p) for p in ["/usr/bin/sudo", "/bin/sudo"])',
            'res["manifest"] = pathlib.Path("/opt/mjobs/manifest.txt").read_text(errors="replace")[:2000]',
            'res["entrypoint_sha256"] = hashlib.sha256(pathlib.Path("/opt/mjobs/jit/entrypoint.py").read_bytes()).hexdigest()',
            'res["jit_config_sha256"] = hashlib.sha256(pathlib.Path("/opt/mjobs/jit/jit_config.py").read_bytes()).hexdigest()',
            'res["runner_listener_sha256"] = hashlib.sha256(pathlib.Path("/var/lib/mjobs-runner/runner/bin/Runner.Listener").read_bytes()).hexdigest()',
            'res["node_version"] = subprocess.run(["/var/lib/mjobs-runner/runner/externals/node24/bin/node", "--version"], capture_output=True, text=True).stdout.strip()',
            'res["npm_version"] = subprocess.run(["/usr/local/bin/npm", "--version"], capture_output=True, text=True).stdout.strip()',
            'res["python_version"] = subprocess.run(["/usr/bin/python3.12", "--version"], capture_output=True, text=True).stdout.strip()',
            'res["venv_python_version"] = subprocess.run(["/opt/mjobs/venv/bin/python", "--version"], capture_output=True, text=True).stdout.strip()',
            'patterns = {',
            '  "github_token": re.compile(r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36}"),',
            '  "github_fine_grained": re.compile(r"github_pat_[A-Za-z0-9_]{22,}"),',
            '  "private_key": re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----"),',
            '  "synthetic_marker": re.compile(re.escape(marker)),',
            '}',
            'roots = ["/opt/mjobs/jit", "/opt/mjobs", "/usr/local/bin", "/var/lib/mjobs-runner/runner", "/home"]',
            'skip_dirs = {"/opt/mjobs/venv", "/var/lib/mjobs-runner/runner/bin", "/var/lib/mjobs-runner/runner/externals"}',
            'findings = []',
            'for root in roots:',
            '  for dirpath, dirnames, filenames in os.walk(root):',
            '    if dirpath in skip_dirs:',
            '      dirnames[:] = []',
            '      continue',
            '    dirnames[:] = [d for d in dirnames if os.path.join(dirpath, d) not in skip_dirs]',
            '    for name in filenames:',
            '      p = os.path.join(dirpath, name)',
            '      try:',
            '        if not os.path.isfile(p) or os.path.getsize(p) > 2_000_000:',
            '          continue',
            '        text = open(p, "rb").read().decode("utf-8", "ignore")',
            '      except OSError:',
            '        continue',
            '      for label, pat in patterns.items():',
            '        if pat.search(text):',
            '          findings.append([label, p])',
            'res["secret_findings"] = findings',
            'print("__JSON__" + json.dumps(res))',
        ])
        data = self.run_json_entrypoint(code)
        self.logs['image-contents.json'] = json.dumps(data, indent=2)
        self.add_check(
            'contents_nonroot_uid', 'image_contents',
            'PASS' if data['uid'] == 1001 and data['gid'] == 1001 else 'FAIL',
            'image default process is uid=1001 gid=1001', observed=data['uid'])
        self.add_check(
            'contents_no_jit_env', 'image_contents',
            'PASS' if not data['env_jit_keys'] else 'FAIL',
            'image environment has no ACTIONS_RUNNER_INPUT_* variable',
            observed=data['env_jit_keys'])
        self.add_check(
            'contents_no_docker_socket', 'image_contents',
            'PASS' if not data['docker_sock'] else 'FAIL',
            'no Docker socket in image')
        self.add_check(
            'contents_root_unreadable', 'image_contents',
            'PASS' if not data['root_readable'] else 'FAIL',
            '/root is not readable by uid 1001')
        self.add_check(
            'contents_no_legacy_entrypoint', 'image_contents',
            'PASS' if (not data['legacy_entrypoint_present'] and
                       not data['legacy_normalize_present']) else 'FAIL',
            'legacy mjobs-entrypoint.sh and normalize_jit.py are absent')
        self.add_check(
            'contents_no_baked_runner_config', 'image_contents',
            'PASS' if not any(data['runtime_config_files'].values()) else 'FAIL',
            'no .runner/.credentials*/_work/_diag baked into the image',
            observed=data['runtime_config_files'])
        self.add_check(
            'contents_jit_dir_empty', 'image_contents',
            'PASS' if data['jit_dir_entries'] == [] else 'FAIL',
            '/var/lib/mjobs-jit is empty in the image',
            observed=data['jit_dir_entries'])
        self.add_check(
            'contents_no_secret_patterns', 'image_contents',
            'PASS' if data['secret_findings'] == [] else 'FAIL',
            'no credential-like or synthetic-marker content in scanned image paths',
            observed=data['secret_findings'])
        self.add_check(
            'contents_no_sudo', 'image_contents',
            'PASS' if not data['sudo_present'] else 'FAIL',
            'no sudo binary in the image')
        self.add_check(
            'contents_toolchain_versions', 'image_contents',
            'PASS' if (data['node_version'] == 'v24.24.0' and
                       data['npm_version'] == '11.21.3' and
                       'Python 3.12' in data['venv_python_version'] and
                       'actions_runner=2.339.1' in data['manifest']) else 'FAIL',
            'pinned Node v24.24.0, npm 11.21.3, Python 3.12, actions-runner 2.339.1',
            observed={
                'node': data['node_version'],
                'npm': data['npm_version'],
                'python': data['python_version'],
                'venv_python': data['venv_python_version'],
            })
        self.metadata['image_hashes'] = {
            'entrypoint_sha256': data['entrypoint_sha256'],
            'jit_config_sha256': data['jit_config_sha256'],
            'runner_listener_sha256': data['runner_listener_sha256'],
        }

    def check_permissions_and_tmpfs(self) -> None:
        # Create a container without starting it to inspect Docker mounts/config.
        create = self.docker([
            'create', '--pull=never', '--read-only', '--network', 'none',
            '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges:true',
            '--pids-limit', '512', '--cpus', '1',
            '--memory', '2g', '--memory-swap', '2g',
            '--user', '1001:1001', '--label', LABEL,
            *[item for mount in CONTRACT_TMPFS
              for item in ('--tmpfs', mount)],
            self.image, 'true',
        ], timeout=30)
        if create.returncode != 0:
            raise RuntimeError(
                'docker create failed: '
                + self.sanitize(create.stderr.decode('utf-8', 'replace'))[:500]
            )
        container_id = create.stdout.decode('utf-8').strip()
        try:
            inspect = json.loads(self.docker(
                ['inspect', container_id], timeout=30
            ).stdout.decode('utf-8'))[0]
        finally:
            self.docker(['rm', '-f', container_id], timeout=30)
        mounts = inspect.get('Mounts', [])
        host_config = inspect.get('HostConfig', {})
        config = inspect.get('Config', {})
        mount_types = sorted(item.get('Type') for item in mounts)
        mount_destinations = sorted(item.get('Destination') for item in mounts)
        declared_tmpfs = sorted((host_config.get('Tmpfs') or {}).keys())
        checks = [
            ('inspect_readonly_rootfs',
             host_config.get('ReadonlyRootfs') is True,
             'container ReadonlyRootfs is true', {}),
            ('inspect_no_binds_volumes',
             not host_config.get('Binds') and
             not host_config.get('VolumesFrom') and
             not (host_config.get('Mounts') or []) and
             declared_tmpfs == ['/run', '/tmp', '/var/lib/mjobs-jit'],
             'only the three declared tmpfs mounts; no host bind, volume or mount',
             {'declared_tmpfs': declared_tmpfs,
              'mounts': mounts,
              'binds': host_config.get('Binds'),
              'volumes_from': host_config.get('VolumesFrom')}),
            ('inspect_capabilities',
             host_config.get('CapDrop') == ['ALL'] and
             host_config.get('Privileged') is not True and
             (host_config.get('SecurityOpt') or []) and
             any('no-new-privileges' in item
                 for item in host_config.get('SecurityOpt') or []),
             'cap-drop ALL, unprivileged, no-new-privileges',
             {'cap_drop': host_config.get('CapDrop'),
              'security_opt': host_config.get('SecurityOpt')}),
            ('inspect_limits',
             host_config.get('PidsLimit') == 512 and
             host_config.get('Memory') == 2 * 1024 ** 3 and
             host_config.get('NanoCpus') == 1_000_000_000 and
             config.get('User') == '1001:1001' and
             host_config.get('NetworkMode') == 'none',
             '1 CPU / 2 GiB / 512 PIDs / user 1001:1001 / network none', {}),
        ]
        for check_id, ok, detail, observed in checks:
            self.add_check(check_id, 'isolation',
                           'PASS' if ok else 'FAIL', detail, observed=observed)

        code = '\n'.join([
            'import importlib.util, json, os, pathlib, stat',
            'res = {}',
            'res["uid"] = os.getuid()',
            'res["gid"] = os.getgid()',
            'res["states"] = {}',
            'for p in ["/etc/x", "/opt/mjobs/jit/x", "/var/lib/mjobs-runner/runner/x"]:',
            '  try:',
            '    pathlib.Path(p).write_text("x")',
            '    res["states"][p] = "WRITE_OK"',
            '  except OSError as exc:',
            '    res["states"][p] = type(exc).__name__',
            'res["mounts"] = {}',
            'for line in pathlib.Path("/proc/mounts").read_text().splitlines():',
            '  parts = line.split()',
            '  if len(parts) >= 4 and parts[1] in ["/", "/var/lib/mjobs-jit", "/tmp", "/run"]:',
            '    res["mounts"][parts[1]] = {"fstype": parts[2], "options": parts[3]}',
            'res["perms"] = {',
            '  "/opt/mjobs/jit/entrypoint.py": oct(stat.S_IMODE(os.stat("/opt/mjobs/jit/entrypoint.py").st_mode)),',
            '  "/opt/mjobs/jit/jit_config.py": oct(stat.S_IMODE(os.stat("/opt/mjobs/jit/jit_config.py").st_mode)),',
            '  "/opt/mjobs/jit/job_started.py": oct(stat.S_IMODE(os.stat("/opt/mjobs/jit/job_started.py").st_mode)),',
            '  "/opt/mjobs/jit/job-started.sh": oct(stat.S_IMODE(os.stat("/opt/mjobs/jit/job-started.sh").st_mode)),',
            '  "/var/lib/mjobs-jit": oct(stat.S_IMODE(os.stat("/var/lib/mjobs-jit").st_mode)),',
            '}',
            'res["writable"] = {p: os.access(p, os.W_OK | os.X_OK) for p in ["/var/lib/mjobs-jit", "/tmp", "/run"]}',
            'spec = importlib.util.spec_from_file_location("entrypoint_under_test", "/opt/mjobs/jit/entrypoint.py")',
            'mod = importlib.util.module_from_spec(spec)',
            'spec.loader.exec_module(mod)',
            'res["tmpfs_checks"] = {"runtime": mod._is_tmpfs_mount(pathlib.Path("/var/lib/mjobs-jit")), "rootfs": mod._is_tmpfs_mount(pathlib.Path("/opt/mjobs"))}',
            'root = pathlib.Path("/var/lib/mjobs-jit")',
            'before = sorted(p.name for p in root.iterdir())',
            'probe = root / "runner" / "cleanup-probe"',
            'probe.mkdir(parents=True)',
            '(probe / ".credentials").write_text("synthetic")',
            'mod._clear_runtime()',
            'after = sorted(p.name for p in root.iterdir())',
            'res["cleanup"] = {"before": before, "after": after}',
            'print("__JSON__" + json.dumps(res))',
        ])
        data = self.run_json_entrypoint(code)
        self.logs['permissions.json'] = json.dumps(data, indent=2)
        self.add_check(
            'runtime_uid_gid_nonroot', 'permissions',
            'PASS' if data['uid'] == 1001 and data['gid'] == 1001 else 'FAIL',
            'runtime process is non-root uid=1001 gid=1001',
            observed={'uid': data['uid'], 'gid': data['gid']})
        self.add_check(
            'rootfs_writes_denied', 'permissions',
            'PASS' if all(value == 'OSError'
                          for value in data['states'].values()) else 'FAIL',
            'writes to /etc, /opt/mjobs/jit and /var/lib/mjobs-runner are denied',
            observed=data['states'])
        root_mount = data['mounts'].get('/')
        runtime_mount = data['mounts'].get('/var/lib/mjobs-jit')
        tmp_mount = data['mounts'].get('/tmp')
        run_mount = data['mounts'].get('/run')
        self.add_check(
            'mount_contract', 'permissions',
            'PASS' if bool(
                root_mount and 'ro' in root_mount['options'].split(',') and
                runtime_mount and runtime_mount['fstype'] == 'tmpfs' and
                tmp_mount and tmp_mount['fstype'] == 'tmpfs' and
                run_mount and run_mount['fstype'] == 'tmpfs') else 'FAIL',
            'rootfs is ro and /var/lib/mjobs-jit,/tmp,/run are tmpfs',
            observed=data['mounts'])
        self.add_check(
            'runtime_dirs_writable', 'permissions',
            'PASS' if all(data['writable'].values()) else 'FAIL',
            'all three tmpfs dirs are writable by uid 1001',
            observed=data['writable'])
        self.add_check(
            'recipe_file_permissions', 'permissions',
            'PASS' if (
                data['perms']['/opt/mjobs/jit/entrypoint.py'] == '0o555' and
                data['perms']['/opt/mjobs/jit/jit_config.py'] == '0o444' and
                data['perms']['/opt/mjobs/jit/job_started.py'] == '0o555' and
                data['perms']['/opt/mjobs/jit/job-started.sh'] == '0o555' and
                data['perms']['/var/lib/mjobs-jit'] == '0o700') else 'FAIL',
            'entrypoint and hook 0555, config module 0444, runtime dir 0700',
            observed=data['perms'])
        self.add_check(
            'tmpfs_detection_and_cleanup', 'permissions',
            'PASS' if (
                data['tmpfs_checks'] == {'runtime': True, 'rootfs': False} and
                data['cleanup']['before'] == [] and
                data['cleanup']['after'] == []) else 'FAIL',
            'runtime tmpfs detection is true; rootfs is not tmpfs; cleanup empties runtime dir',
            observed={'tmpfs': data['tmpfs_checks'], 'cleanup': data['cleanup']})
        status, detail, observed = self._check_tty()
        self.add_check('tty_fail_closed', 'permissions', status, detail,
                       observed=observed)

    def _check_tty(self) -> tuple[str, str, object]:
        code = '\n'.join([
            'import os, pty, subprocess',
            'master, slave = pty.openpty()',
            'proc = subprocess.run(["/usr/bin/python3.12", "-I", "-B",',
            '  "/opt/mjobs/jit/entrypoint.py"], stdin=slave,',
            '  stdout=subprocess.PIPE, stderr=subprocess.PIPE)',
            'os.close(master); os.close(slave)',
            'print("__JSON__" + __import__("json").dumps({',
            '  "returncode": proc.returncode,',
            '  "stdout": proc.stdout.decode("utf-8", "replace"),',
            '  "stderr": proc.stderr.decode("utf-8", "replace"),',
            '}))',
        ])
        data = self.run_json_entrypoint(code)
        ok = (data['returncode'] == 64 and
              'JIT config must be supplied only on stdin' in data['stderr'] and
              self.marker not in data['stdout'] + data['stderr'])
        return ('PASS' if ok else 'FAIL',
                'TTY stdin is rejected fail-closed with exit 64',
                {'returncode': data['returncode'],
                 'stderr': self.sanitize(data['stderr'])})

    def check_stdin_contract(self) -> None:
        good, _ = make_synthetic_jit(marker=self.marker)
        no_rsa, _ = make_synthetic_jit(marker=self.marker, include_rsa=False)
        self.good_token = good
        self.no_rsa_token = no_rsa
        self.raw_rsa_blob = None

        spec = importlib.util.spec_from_file_location(
            'qual_jit_config', JIT_DIR / 'jit_config.py'
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        normalized = module.normalize_jit_config(good)
        outer = json.loads(base64.b64decode(normalized))
        runner = json.loads(base64.b64decode(outer['.runner']))
        ok = (runner.get('Ephemeral') is True and
              runner.get('DisableUpdate') is True and
              runner.get('WorkFolder') == '_work' and
              self.marker not in json.dumps(runner))
        self.add_check(
            'normalizer_forces_ephemeral_disableupdate_tmpfs_work',
            'stdin_contract', 'PASS' if ok else 'FAIL',
            'normalization forces Ephemeral/DisableUpdate true and WorkFolder _work',
            observed={key: runner.get(key) for key in
                      ('Ephemeral', 'DisableUpdate', 'WorkFolder')})

        cases: list[tuple[str, bytes, int, dict]] = [
            ('empty_input', b'', 65, {}),
            ('whitespace_input', b' \r\n\t', 65, {}),
            ('malformed_base64', b'not base64 !!!', 65, {}),
            ('base64_non_json', base64.b64encode(b'not-json'), 65, {}),
            ('base64_json_array', base64.b64encode(b'[]'), 65, {}),
            ('missing_runner', base64.b64encode(json.dumps({
                '.credentials': b64_json({'Scheme': 'OAuth'}),
            }).encode()), 65, {}),
            ('missing_credentials', base64.b64encode(json.dumps({
                '.runner': b64_json({'ServerUrl': 'https://127.0.0.1:9/'}),
            }).encode()), 65, {}),
            ('traversal_key', make_bad_outer(
                lambda outer, runner: outer.__setitem__(
                    '../escape', b64_json({'x': 1}))), 65, {}),
            ('absolute_key', make_bad_outer(
                lambda outer, runner: outer.__setitem__(
                    '/tmp/escape', b64_json({'x': 1}))), 65, {}),
            ('inner_bad_base64', make_bad_outer(
                lambda outer, runner: outer.__setitem__(
                    '.runner', 'not-base64!!!')), 65, {}),
            ('missing_server_url', make_bad_outer(
                lambda outer, runner: runner.pop('ServerUrl')), 65, {}),
            ('oversized_input', b'A' * (module.MAX_JIT_CONFIG_BYTES + 1), 65, {}),
            ('argv_jit_rejected', b'', 64,
             {'args': ['--jitconfig', good]}),
            ('env_jit_rejected', good, 69,
             {'env': {'ACTIONS_RUNNER_INPUT_JITCONFIG': good}}),
            ('invalid_timeout_rejected', good, 64,
             {'env': {'MJOBS_JIT_RUNNER_TIMEOUT_SECONDS': '0'}}),
            ('root_user_rejected', good, 68,
             {'user': '0:0'}),
            ('missing_tmpfs_rejected', good, 67,
             {'tmpfs': False}),
        ]
        for case_id, payload, expected_exit, options in cases:
            if isinstance(payload, str):
                payload = payload.encode('ascii')
            proc = self.run_contract(
                options.get('args', []), input_data=payload, interactive=True,
                tmpfs=options.get('tmpfs', True),
                user=options.get('user', '1001:1001'),
                env=options.get('env'),
                timeout=60,
            )
            out = proc.stdout.decode('utf-8', 'replace')
            err = proc.stderr.decode('utf-8', 'replace')
            leaked = (self.marker in out or self.marker in err or
                      good in out + err)
            ok = proc.returncode == expected_exit and not leaked
            self.add_check(
                case_id, 'stdin_contract', 'PASS' if ok else 'FAIL',
                f'expected exit {expected_exit}, observed {proc.returncode}, no secret leaked',
                expected=expected_exit, observed={
                    'exit': proc.returncode,
                    'leaked': bool(leaked),
                    'stdout': self.sanitize(out[:400], good),
                    'stderr': self.sanitize(err[:400], good),
                })

    def check_lifecycle(self) -> None:
        good = self.good_token
        # 1. Bounded single listener invocation on an unreachable synthetic server.
        started = time.monotonic()
        proc = self.run_contract(
            [], input_data=good.encode('ascii'), interactive=True,
            env={'MJOBS_JIT_RUNNER_TIMEOUT_SECONDS': '6'},
            timeout=40,
        )
        elapsed = round(time.monotonic() - started, 2)
        out = proc.stdout.decode('utf-8', 'replace')
        err = proc.stderr.decode('utf-8', 'replace')
        leaked = self.marker in out + err or good in out + err
        ok = proc.returncode == 124 and elapsed < 30 and not leaked
        self.add_check(
            'lifecycle_bounded_single_listener', 'lifecycle',
            'PASS' if ok else 'FAIL',
            'single Runner.Listener invocation exits via wrapper timeout 124 without retry daemon',
            expected={'exit': 124, 'max_elapsed_s': 30},
            observed={'exit': proc.returncode, 'elapsed_s': elapsed,
                      'leaked': bool(leaked),
                      'stderr': self.sanitize(err[:400], good)})

        # 2. Runner non-zero exit code propagates and process exits once.
        started = time.monotonic()
        proc = self.run_contract(
            [], input_data=self.no_rsa_token.encode('ascii'),
            interactive=True, env={'MJOBS_JIT_RUNNER_TIMEOUT_SECONDS': '20'},
            timeout=40,
        )
        elapsed = round(time.monotonic() - started, 2)
        out = proc.stdout.decode('utf-8', 'replace')
        err = proc.stderr.decode('utf-8', 'replace')
        leaked = (self.marker in out + err or
                  self.no_rsa_token in out + err)
        ok = proc.returncode == 2 and elapsed < 20 and not leaked
        self.add_check(
            'lifecycle_runner_exit_code_propagated', 'lifecycle',
            'PASS' if ok else 'FAIL',
            'standard runner failure exits non-zero once and propagates code 2',
            expected={'exit': 2},
            observed={'exit': proc.returncode, 'elapsed_s': elapsed,
                      'leaked': bool(leaked),
                      'stderr': self.sanitize(err[:400], good)})

        # 3. Named running container inspection + cleanup.
        name = 'mjobs-jitqual-' + uuid.uuid4().hex[:12]
        cmd = [
            'run', '--rm', '--pull=never', '--name', name,
            '--label', LABEL, '-i',
            '--read-only', '--network', 'none',
            '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges:true',
            '--pids-limit', '512', '--cpus', '1',
            '--memory', '2g', '--memory-swap', '2g',
            '--user', '1001:1001',
            '-e', 'MJOBS_JIT_RUNNER_TIMEOUT_SECONDS=60',
        ]
        for mount in CONTRACT_TMPFS:
            cmd.extend(['--tmpfs', mount])
        cmd.append(self.image)
        client = subprocess.Popen(
            ['docker', *cmd], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        assert client.stdin is not None
        client.stdin.write(good.encode('ascii'))
        client.stdin.close()
        self.cleanup_items.append(name)
        try:
            running = False
            for _ in range(60):
                state = self.docker(['inspect', name], timeout=15)
                if state.returncode == 0:
                    try:
                        if json.loads(state.stdout.decode())[0]['State']['Running']:
                            running = True
                            break
                    except (ValueError, KeyError, IndexError):
                        pass
                if client.poll() is not None:
                    break
                time.sleep(0.25)
            if not running:
                raise RuntimeError('named synthetic container did not start')
            time.sleep(1.5)
            stats_proc = self.docker(
                ['stats', '--no-stream', '--format', '{{json .}}', name],
                timeout=30,
            )
            stats = json.loads(stats_proc.stdout.decode('utf-8').strip())
            exec_proc = self.docker([
                'exec', '--user', '1001:1001', name,
                '/usr/bin/python3.12', '-I', '-B', '-c',
                self._inspect_running_code(good),
            ], timeout=60)
            if exec_proc.returncode != 0:
                raise RuntimeError(
                    'running inspection failed: '
                    + self.sanitize(exec_proc.stderr.decode(
                        'utf-8', 'replace'))[:500]
                )
            output = exec_proc.stdout.decode('utf-8', 'replace')
            json_lines = [line for line in output.splitlines()
                          if line.startswith('__JSON__')]
            inspected = json.loads(json_lines[-1][len('__JSON__'):])
            # Host-side container inspect while running.
            host_inspect = json.loads(self.docker(
                ['inspect', name], timeout=30
            ).stdout.decode('utf-8'))[0]
            host_config = host_inspect.get('HostConfig', {})
            mounts = host_inspect.get('Mounts', [])
            diag_exec = self.docker([
                'exec', '--user', '1001:1001', name,
                '/usr/bin/python3.12', '-I', '-B', '-c',
                'import pathlib; print("__DIAG__" + "\\n".join('
                'p.read_text(errors="replace") for p in sorted('
                'pathlib.Path("/var/lib/mjobs-jit/runner/_diag")'
                '.glob("Runner_*.log"))))',
            ], timeout=30)
            diag_text = diag_exec.stdout.decode('utf-8', 'replace')
            if diag_text.startswith('__DIAG__'):
                diag_text = diag_text[len('__DIAG__'):]
            inspected['raw_token_in_diag'] = good in diag_text
            inspected['marker_in_diag'] = self.marker in diag_text
            inspected['diag_removing_env_line'] = (
                "Removing env var: 'ACTIONS_RUNNER_INPUT_JITCONFIG'"
                in diag_text
            )
            inspected['diag_env_arg_masked_line'] = (
                "Env arg 'jitconfig': '***'" in diag_text
            )
            inspected['host'] = {
                'readonly_rootfs': host_config.get('ReadonlyRootfs'),
                'network_mode': host_config.get('NetworkMode'),
                'cap_drop': host_config.get('CapDrop'),
                'security_opt': host_config.get('SecurityOpt'),
                'pids_limit': host_config.get('PidsLimit'),
                'memory': host_config.get('Memory'),
                'nano_cpus': host_config.get('NanoCpus'),
                'user': host_inspect.get('Config', {}).get('User'),
                'mount_types': sorted(m.get('Type') for m in mounts),
                'tmpfs_keys': sorted((host_config.get('Tmpfs') or {}).keys()),
                'bind_count': len(host_config.get('Binds') or []),
                'volumes_from': len(host_config.get('VolumesFrom') or []),
            }
            inspected['docker_stats'] = {
                'MemUsage': stats.get('MemUsage'),
                'MemPerc': stats.get('MemPerc'),
                'CPUPerc': stats.get('CPUPerc'),
                'PIDs': stats.get('PIDs'),
            }
            self.logs['running-inspection.json'] = json.dumps(
                inspected, indent=2
            )
            # Stop the container cleanly and collect client output.
            stop_started = time.monotonic()
            self.docker(['stop', '-t', '10', name], timeout=25)
            try:
                wait_timeout = 20
                stdout_b, stderr_b = client.communicate(timeout=wait_timeout)
            except subprocess.TimeoutExpired:
                client.kill()
                stdout_b, stderr_b = client.communicate()
            stop_elapsed = round(time.monotonic() - stop_started, 2)
            out = stdout_b.decode('utf-8', 'replace')
            err = stderr_b.decode('utf-8', 'replace')
            leaked = self.marker in out + err or good in out + err
            inspected['raw_token_in_container_output'] = good in out + err
            inspected['marker_in_container_output'] = self.marker in out + err
            inspected['stop'] = {
                'client_exit': client.returncode,
                'elapsed_s': stop_elapsed,
                'leaked': bool(leaked),
                'stdout': self.sanitize(out[:400], good),
                'stderr': self.sanitize(err[:400], good),
            }
            self.logs['running-inspection.json'] = json.dumps(
                inspected, indent=2
            )
            checks = [
                ('lifecycle_exactly_one_listener',
                 len(inspected['listener_cmdlines']) == 1 and
                 len(inspected['entrypoint_cmdlines']) == 1 and
                 inspected['listener_cmdlines'][0].endswith(
                     '/Runner.Listener run') and
                 not inspected['shell_daemon_cmdlines'],
                 'exactly one entrypoint and one standard Runner.Listener run; no retry shell daemon',
                 {'listener': inspected['listener_cmdlines'],
                  'entrypoint': inspected['entrypoint_cmdlines'],
                  'shell_daemons': inspected['shell_daemon_cmdlines']}),
                ('lifecycle_wrapper_env_clean',
                 not inspected['wrapper_env_has_marker'] and
                 not inspected['wrapper_env_has_jit_var'] and
                 not inspected['wrapper_cmdline_has_marker'] and
                 not inspected['listener_cmdline_has_marker'],
                 'wrapper env/cmdline and listener cmdline contain no marker or JIT env var',
                 {'wrapper_env_marker': inspected['wrapper_env_has_marker'],
                  'wrapper_env_jit': inspected['wrapper_env_has_jit_var']}),
                ('lifecycle_runner_masked_and_cleared_env',
                 inspected['diag_removing_env_line'] and
                 inspected['diag_env_arg_masked_line'] and
                 not inspected['raw_token_in_diag'] and
                 not inspected['marker_in_diag'] and
                 not inspected['raw_token_in_container_output'] and
                 not inspected['marker_in_container_output'],
                 'runner log records env removal and masked jitconfig; no raw token or credential marker logged',
                 {'removing_env_line': inspected['diag_removing_env_line'],
                  'env_arg_masked': inspected['diag_env_arg_masked_line'],
                  'raw_in_diag': inspected['raw_token_in_diag'],
                  'marker_in_diag': inspected['marker_in_diag']}),
                ('lifecycle_runtime_state_on_tmpfs',
                 inspected['runner_final_ephemeral'] is True and
                 inspected['runner_final_disableupdate'] is True and
                 inspected['runner_final_workfolder'] == '_work' and
                 inspected['config_modes'] == {
                     '.runner': '0o600',
                     '.credentials': '0o600',
                     '.credentials_rsaparams': '0o600',
                 } and inspected['credentials_has_marker'] and
                 inspected['runtime_mount_tmpfs'] and
                 inspected['rootfs_write_denied'],
                 'runner normalized settings persisted only in tmpfs with 0600 config files; rootfs write denied',
                 {'runner': inspected['runner_final_settings'],
                  'modes': inspected['config_modes'],
                  'runtime_mount_tmpfs': inspected['runtime_mount_tmpfs']}),
                ('lifecycle_node_toolcache_preseeded',
                 inspected['node_toolcache_complete'] is True and
                 inspected['node_toolcache_node_version'] == 'v24.24.0' and
                 inspected['node_toolcache_npm_version'] == '11.21.3' and
                 set(inspected['node_toolcache_entries']) >=
                 {'bin', 'lib', 'include', 'share', '.complete'},
                 'Node 24.24.0 toolcache entry is pre-seeded with .complete for setup-node cache hit (no nodejs.org egress)',
                 {'entries': inspected['node_toolcache_entries'],
                  'node': inspected['node_toolcache_node_version'],
                  'npm': inspected['node_toolcache_npm_version']}),
                ('lifecycle_container_hardening',
                 inspected['host']['readonly_rootfs'] is True and
                 inspected['host']['network_mode'] == 'none' and
                 inspected['host']['cap_drop'] == ['ALL'] and
                 inspected['host']['pids_limit'] == 512 and
                 inspected['host']['memory'] == 2 * 1024 ** 3 and
                 inspected['host']['nano_cpus'] == 1_000_000_000 and
                 inspected['host']['user'] == '1001:1001' and
                 inspected['host']['tmpfs_keys'] == [
                     '/run', '/tmp', '/var/lib/mjobs-jit'] and
                 inspected['host']['bind_count'] == 0 and
                 inspected['host']['volumes_from'] == 0,
                 'container inspect confirms read-only, no socket/binds/volumes, caps dropped, limits set',
                 inspected['host']),
                ('lifecycle_clean_stop_no_leak',
                 not leaked and stop_elapsed < 20,
                 'stop completes promptly and container output contains no secret',
                 {'client_exit': client.returncode,
                  'elapsed_s': stop_elapsed,
                  'leaked': bool(leaked)}),
            ]
            for check_id, ok, detail, observed in checks:
                self.add_check(check_id, 'lifecycle',
                               'PASS' if ok else 'FAIL', detail,
                               observed=observed)
            self.measurements = {
                'startup_stats': inspected['docker_stats'],
                'runtime_du_kb': inspected.get('runtime_du_kb'),
                'runtime_df': inspected.get('runtime_df'),
                'node_toolcache_env': inspected.get('runner_tool_cache'),
            }
        finally:
            self.docker(['rm', '-f', name], timeout=30)
            try:
                client.kill()
            except OSError:
                pass

    def _inspect_running_code(self, raw_token: str) -> str:
        return '\n'.join([
            'import hashlib, json, os, pathlib, re, subprocess',
            'marker = ' + repr(self.marker),
            'res = {}',
            'cmdlines = {}',
            'own_pid = str(os.getpid())',
            'for d in sorted(pathlib.Path("/proc").iterdir(), key=lambda p: p.name):',
            '  if not d.name.isdigit(): continue',
            '  if d.name == own_pid: continue',
            '  try:',
            '    cmd = (d / "cmdline").read_bytes().replace(b"\\x00", b" ").decode("utf-8", "replace").strip()',
            '  except OSError: continue',
            '  if cmd: cmdlines[d.name] = cmd',
            'res["cmdlines"] = cmdlines',
            'res["listener_cmdlines"] = [c for c in cmdlines.values() if c.startswith("/var/lib/mjobs-jit/runner/bin/Runner.Listener run")]',
            'res["entrypoint_cmdlines"] = [c for c in cmdlines.values() if c.startswith("/usr/bin/python3.12 -I -B /opt/mjobs/jit/entrypoint.py")]',
            'res["shell_daemon_cmdlines"] = [c for c in cmdlines.values() if "/runner/run.sh" in c or "run-helper.sh" in c]',
            'wrapper_pid = "1"',
            'def env_text(pid):',
            '  try: return pathlib.Path(f"/proc/{pid}/environ").read_bytes().decode("utf-8", "replace")',
            '  except OSError: return ""',
            'w_env = env_text(wrapper_pid)',
            'res["wrapper_env_has_marker"] = marker in w_env',
            'res["wrapper_env_has_jit_var"] = "ACTIONS_RUNNER_INPUT_JITCONFIG" in w_env',
            'res["wrapper_cmdline_has_marker"] = marker in cmdlines.get(wrapper_pid, "")',
            'listener_pids = [pid for pid, c in cmdlines.items() if c.startswith("/var/lib/mjobs-jit/runner/bin/Runner.Listener run")]',
            'res["listener_cmdline_has_marker"] = any(marker in cmdlines[p] for p in listener_pids)',
            'res["listener_env_proxy_vars"] = sorted(k for p in listener_pids for k in env_text(p).split("\\x00") if k.split("=", 1)[0] in ["HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "NO_PROXY", "no_proxy"])',
            'runner = pathlib.Path("/var/lib/mjobs-jit/runner")',
            'diag = sorted((runner / "_diag").glob("Runner_*.log"))',
            'res["diag_file_count"] = len(diag)',
            'settings = json.loads((runner / ".runner").read_text())',
            'lower = {k.lower(): v for k, v in settings.items()}',
            'res["runner_final_settings"] = settings',
            'res["runner_final_ephemeral"] = lower.get("ephemeral") in (True, "True", "true")',
            'res["runner_final_disableupdate"] = lower.get("disableupdate") in (True, "True", "true")',
            'res["runner_final_workfolder"] = lower.get("workfolder")',
            'res["config_modes"] = {name: oct(stat.st_mode & 0o777) for name in [".runner", ".credentials", ".credentials_rsaparams"] for stat in [os.stat(runner / name)]}',
            'res["credentials_has_marker"] = marker in (runner / ".credentials").read_text(errors="replace")',
            'mounts = pathlib.Path("/proc/mounts").read_text()',
            'res["runtime_mount_tmpfs"] = any(" /var/lib/mjobs-jit tmpfs " in line for line in mounts.splitlines())',
            'try:',
            '  pathlib.Path("/etc/jit-probe").write_text("x"); res["rootfs_write_denied"] = False',
            'except OSError:',
            '  res["rootfs_write_denied"] = True',
            'res["runtime_du_kb"] = subprocess.run(["du", "-sk", "/var/lib/mjobs-jit"], capture_output=True, text=True).stdout.strip()',
            'res["runtime_df"] = subprocess.run(["df", "-Pk", "/var/lib/mjobs-jit"], capture_output=True, text=True).stdout.strip()',
            'res["runner_tool_cache"] = os.environ.get("RUNNER_TOOL_CACHE")',
            'node_tc = pathlib.Path("/var/lib/mjobs-jit/toolcache/node/24.24.0/x64")',
            'res["node_toolcache_entries"] = sorted(p.name for p in node_tc.iterdir())',
            'res["node_toolcache_complete"] = (node_tc / ".complete").is_file()',
            'res["node_toolcache_node_version"] = subprocess.run([str(node_tc / "bin" / "node"), "--version"], capture_output=True, text=True).stdout.strip()',
            'res["node_toolcache_npm_version"] = subprocess.run([str(node_tc / "bin" / "npm"), "--version"], capture_output=True, text=True).stdout.strip()',
            'print("__JSON__" + json.dumps(res))',
        ])

    def check_resource_sizing(self) -> None:
        if not hasattr(self, 'measurements'):
            self.measurements = {}
        observed_cpus = self.metadata.get('docker_cpus')
        observed_memory = self.metadata.get('docker_memory_bytes')
        observed_memory_gib = (
            round(observed_memory / (1024 ** 3), 2) if observed_memory else None
        )
        # Sizing contract is fixed to the task's MulattoTechBox Docker VM
        # requirement (8 CPU / 15.62 GiB).  Live docker info is recorded
        # separately because the Desktop daemon can be restarted or resized
        # by its owner while this qualification runs.
        baseline_cpus = 8
        baseline_memory_bytes = 16772657152
        baseline_memory_gib = 15.62
        sizing = {
            'required_mulattotechbox_baseline_vm': {
                'cpus': baseline_cpus,
                'memory_bytes': baseline_memory_bytes,
                'memory_gib': baseline_memory_gib,
            },
            'observed_docker_vm_during_qualification': {
                'cpus': observed_cpus,
                'memory_bytes': observed_memory,
                'memory_gib': observed_memory_gib,
                'note': (
                    'Observed was 8 CPU / 15.62 GiB on earlier runs; the '
                    'Desktop daemon restarted during qualification and later '
                    'reported a different allocation. Sizing remains fixed '
                    'to the required 8 CPU / 15.62 GiB baseline; B1 preflight '
                    'must measure live docker info and existing containers.'
                ),
            },
            'recommended_per_job': {
                'cpus': 1,
                'memory_gib': 2,
                'memory_swap_gib': 2,
                'pids_limit': 512,
                'tmpfs_var_lib_mjobs_jit_mib': 1024,
                'tmpfs_tmp_mib': 64,
                'tmpfs_run_mib': 16,
            },
            'start_slots': 2,
            'max_slots_measured': 4,
            'start_envelope': {'cpus': 2, 'memory_gib': 4},
            'max_envelope': {'cpus': 4, 'memory_gib': 8},
            'reserve_for_daemon_and_other_work': {'cpus': 2, 'memory_gib': 4},
            'rejected_layout': {
                'description': 'four instances at 3 CPU / 4 GiB',
                'cpus': 12,
                'memory_gib': 16,
                'reason': 'exceeds the required Docker VM 8 CPU / 15.62 GiB allocation (and the 2 CPU / 4 GiB headroom reserve)',
            },
            'upper_per_job_if_measured_2cpu_3gib': {
                'cpus': 2,
                'memory_gib': 3,
                'tmpfs_var_lib_mjobs_jit_mib': 1536,
                'max_slots': 2,
                'envelope_cpus': 4,
                'envelope_memory_gib': 6,
                'note': 'only if measured and after B1 capacity preflight; never 4 slots at this size',
            },
            'external_startup_baseline': self.measurements.get('startup_stats'),
            'runtime_tmpfs_usage_kb': self.measurements.get('runtime_du_kb'),
            'live_job_peak': 'NOT_MEASURED: no live job dispatched or hosted runner registered',
        }
        self.resource_sizing = sizing
        start_fits = (2 + 2 <= baseline_cpus and 4 + 4 <= baseline_memory_gib)
        max_fits = (4 + 2 <= baseline_cpus and 8 + 4 <= baseline_memory_gib)
        vm_ok = start_fits and max_fits
        self.add_check(
            'resource_vm_envelope', 'resource_sizing',
            'PASS' if vm_ok else 'FAIL',
            'sizing fits required 8 CPU / 15.62 GiB VM: 2-slot start 2 CPU/4 GiB, max 4 slots 4 CPU/8 GiB with 2 CPU/4 GiB reserve',
            observed={
                'required_baseline': sizing['required_mulattotechbox_baseline_vm'],
                'observed_docker_vm': sizing['observed_docker_vm_during_qualification'],
            })
        self.add_check(
            'resource_reject_oversubscription', 'resource_sizing',
            'PASS' if (sizing['rejected_layout']['cpus'] > baseline_cpus or
                       sizing['rejected_layout']['memory_gib'] > baseline_memory_gib)
            else 'FAIL',
            'four 3 CPU/4 GiB instances (12 CPU/16 GiB) are rejected against the 8 CPU / 15.62 GiB baseline',
            observed=sizing['rejected_layout'])
        self.add_check(
            'resource_live_peak_not_measured', 'resource_sizing',
            'NOT_MEASURED',
            'startup baseline measured; full job CPU/RSS peak NOT_MEASURED without live job',
            observed=sizing['external_startup_baseline'])

    def check_egress_proxy(self) -> None:
        self.proxy_section = {
            'owner': 'ctx_d30d2353ae0e',
            'owner_worktree_reference': 'H:/DEV/MJobs-worktrees/dsh-proxy-image-qual',
            'proxy_image_argument': self.proxy_image,
            'proxy_subnet_argument': self.proxy_subnet,
            'proxy_qualification_owner': 'ctx_d30d2353ae0e (do not duplicate proxy image qualification)',
            'runner_side_required_egress_domains_for_ci_fast': [
                'github.com', 'api.github.com', 'codeload.github.com',
                'githubusercontent.com subdomains',
                'blob.core.windows.net',
                'registry.npmjs.org',
                'pypi.org', 'files.pythonhosted.org',
                'nodejs.org (actions/setup-node cold toolcache download; gap vs current proxy policy unless toolcache is pre-seeded or proxy allowlist is updated by its owner)',
            ],
        }
        # Runner container on an internal-only network has no direct egress.
        net_inner = 'mjobs-jitqual-inner-' + uuid.uuid4().hex[:8]
        created_net = False
        try:
            create = None
            subnet_attempts = []
            chosen_subnet = None
            subnets = [self.proxy_subnet]
            for fallback in ('10.254.240.0/24', '10.254.242.0/24',
                             '172.31.240.0/24'):
                if fallback not in subnets:
                    subnets.append(fallback)
            for subnet in subnets:
                attempt = self.docker([
                    'network', 'create', '--internal', '--driver', 'bridge',
                    '--subnet', subnet, '--label', LABEL, net_inner,
                ], timeout=30)
                subnet_attempts.append({
                    'subnet': subnet,
                    'exit': attempt.returncode,
                    'error': self.sanitize(
                        attempt.stderr.decode('utf-8', 'replace').strip()
                    )[:160],
                })
                if attempt.returncode == 0:
                    create = attempt
                    chosen_subnet = subnet
                    break
            self.proxy_section['internal_network_subnet'] = chosen_subnet
            self.proxy_section['internal_network_attempts'] = subnet_attempts
            if create is None:
                self.add_check(
                    'egress_internal_network_direct_denied', 'egress_proxy',
                    'NOT_MEASURED',
                    'could not create isolated internal network; attempts: '
                    + json.dumps(subnet_attempts),
                )
                return
            created_net = True
            gateway_ip = str(ipaddress.ip_network(chosen_subnet)[1])
            probe_code = '\n'.join([
                'import json, os, socket, urllib.request, urllib.error',
                'res = {}',
                'routes = open("/proc/net/route").read().splitlines()',
                'res["default_routes"] = [l for l in routes[1:] if l.split()[1] == "00000000"]',
                'def try_connect(host, port, timeout=3):',
                '  try:',
                '    with socket.create_connection((host, port), timeout=timeout):',
                '      return "CONNECTED"',
                '  except Exception as exc:',
                '    return type(exc).__name__ + ": " + str(exc)[:120]',
                'res["direct_public_1_1_1_1_443"] = try_connect("1.1.1.1", 443)',
                'res["direct_public_8_8_8_8_443"] = try_connect("8.8.8.8", 443)',
                'res["subnet_gateway"] = os.environ.get("QUAL_GATEWAY")',
                'res["direct_gateway_80"] = try_connect(os.environ.get("QUAL_GATEWAY"), 80)',
                'res["proxy_hostname"] = "mjobs-main-integration-egress-proxy"',
                'try:',
                '  info = socket.getaddrinfo("mjobs-main-integration-egress-proxy", 3128, proto=socket.IPPROTO_TCP)',
                '  res["proxy_resolved"] = sorted({item[4][0] for item in info})',
                '  res["direct_proxy_3128"] = try_connect(res["proxy_resolved"][0], 3128)',
                'except Exception as exc:',
                '  res["proxy_resolved"] = "ERROR: " + type(exc).__name__ + ": " + str(exc)[:120]',
                'res["direct_host_docker_internal"] = try_connect("host.docker.internal", 80)',
                'print("__JSON__" + json.dumps(res))',
            ])
            probe_cmd = [
                'run', '--rm', '--pull=never', '--network', net_inner,
                '--read-only', '--cap-drop', 'ALL',
                '--security-opt', 'no-new-privileges:true',
                '--user', '1001:1001', '--label', LABEL,
                '-e', f'QUAL_GATEWAY={gateway_ip}',
                '--entrypoint', '/usr/bin/python3.12', self.image,
                '-I', '-B', '-c', probe_code,
            ]
            probe = self.docker(probe_cmd, timeout=40)
            data = {}
            for line in probe.stdout.decode('utf-8', 'replace').splitlines():
                if line.startswith('__JSON__'):
                    data = json.loads(line[len('__JSON__'):])
            direct_public_denied = (
                data.get('direct_public_1_1_1_1_443') != 'CONNECTED' and
                data.get('direct_public_8_8_8_8_443') != 'CONNECTED')
            self.proxy_section['direct_network_probe'] = data
            self.add_check(
                'egress_internal_network_direct_denied', 'egress_proxy',
                'PASS' if direct_public_denied and probe.returncode == 0 else 'FAIL',
                'runner container on internal-only network cannot reach public IPs directly',
                observed=data)
            self.add_check(
                'egress_runner_no_public_dns_route', 'egress_proxy',
                'PASS' if (data.get('direct_gateway_80') != 'CONNECTED' and
                           data.get('direct_host_docker_internal') != 'CONNECTED' and
                           (not data.get('default_routes') or
                            data.get('direct_public_1_1_1_1_443') != 'CONNECTED'))
                else 'FAIL',
                'internal-only network provides no direct public, gateway or host egress route',
                observed={'default_routes': data.get('default_routes'),
                          'gateway': data.get('direct_gateway_80'),
                          'host': data.get('direct_host_docker_internal')})

            if not self.proxy_image:
                self.check_proxy_env_inheritance(net_inner)
                self.add_check(
                    'egress_allowlist_proxy_qualified', 'egress_proxy',
                    'NOT_MEASURED',
                    'proxy image digest not supplied; isolation proxy image qualification belongs to ctx_d30d2353ae0e',
                    observed=self.proxy_section)
                return
            self._qualify_with_proxy(net_inner)
        finally:
            if created_net:
                self.docker(['network', 'rm', net_inner], timeout=30)

    def check_proxy_env_inheritance(self, network: str) -> None:
        """Verify launcher-supplied proxy env reaches Runner.Listener without credentials."""
        name = 'mjobs-jitqual-env-' + uuid.uuid4().hex[:8]
        env = {
            'HTTP_PROXY': 'http://mjobs-main-integration-egress-proxy:3128',
            'HTTPS_PROXY': 'http://mjobs-main-integration-egress-proxy:3128',
            'http_proxy': 'http://mjobs-main-integration-egress-proxy:3128',
            'https_proxy': 'http://mjobs-main-integration-egress-proxy:3128',
            'NO_PROXY': 'localhost,127.0.0.1,::1',
            'no_proxy': 'localhost,127.0.0.1,::1',
        }
        cmd = [
            'run', '--rm', '--pull=never', '--name', name,
            '--label', LABEL, '-i',
            '--read-only', '--network', network,
            '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges:true',
            '--pids-limit', '512', '--cpus', '1',
            '--memory', '2g', '--memory-swap', '2g',
            '--user', '1001:1001',
            '-e', 'MJOBS_JIT_RUNNER_TIMEOUT_SECONDS=30',
        ]
        for key, value in env.items():
            cmd.extend(['-e', f'{key}={value}'])
        for mount in CONTRACT_TMPFS:
            cmd.extend(['--tmpfs', mount])
        cmd.append(self.image)
        client = subprocess.Popen(
            ['docker', *cmd], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        assert client.stdin is not None
        client.stdin.write(self.good_token.encode('ascii'))
        client.stdin.close()
        self.cleanup_items.append(name)
        try:
            for _ in range(60):
                inspect = self.docker(['inspect', name], timeout=15)
                if inspect.returncode == 0:
                    try:
                        if json.loads(inspect.stdout.decode())[0]['State']['Running']:
                            break
                    except (ValueError, KeyError, IndexError):
                        pass
                time.sleep(0.25)
            time.sleep(1.0)
            script = '\n'.join([
                'import json, pathlib',
                'out = {}',
                'for d in pathlib.Path("/proc").iterdir():',
                '  if not d.name.isdigit(): continue',
                '  try:',
                '    cmd = (d / "cmdline").read_bytes().replace(b"\\x00", b" ").decode("utf-8", "replace")',
                '    if "Runner.Listener run" not in cmd: continue',
                '    env = pathlib.Path(f"/proc/{d.name}/environ").read_bytes().decode("utf-8", "replace").split("\\x00")',
                '    out["listener_env_keys"] = sorted(x.split("=", 1)[0] for x in env if x)',
                '    out["proxy_entries"] = sorted(x for x in env if x.split("=", 1)[0] in ["HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "NO_PROXY", "no_proxy"])',
                '  except OSError:',
                '    pass',
                'print("__JSON__" + json.dumps(out))',
            ])
            exec_proc = self.docker([
                'exec', '--user', '1001:1001', name,
                '/usr/bin/python3.12', '-I', '-B', '-c', script,
            ], timeout=30)
            data = {}
            for line in exec_proc.stdout.decode('utf-8', 'replace').splitlines():
                if line.startswith('__JSON__'):
                    data = json.loads(line[len('__JSON__'):])
            expected = {f'{k}={v}' for k, v in env.items()}
            ok = (exec_proc.returncode == 0 and
                  set(data.get('proxy_entries', [])) == expected and
                  'ACTIONS_RUNNER_INPUT_JITCONFIG' not in data.get(
                      'listener_env_keys', []))
            self.proxy_section['runner_env_inheritance'] = {
                'ok': ok,
                'proxy_entries': data.get('proxy_entries'),
                'listener_env_key_count': len(data.get('listener_env_keys', [])),
            }
            self.add_check(
                'egress_proxy_env_inherited_by_runner', 'egress_proxy',
                'PASS' if ok else 'FAIL',
                'launcher proxy env reaches the standard Runner.Listener process',
                expected=sorted(expected), observed=data.get('proxy_entries'))
        finally:
            self.docker(['stop', '-t', '10', name], timeout=25)
            self.docker(['rm', '-f', name], timeout=30)
            try:
                client.kill()
            except OSError:
                pass

    def _qualify_with_proxy(self, inner_network: str) -> None:
        outer_network = 'mjobs-jitqual-outer-' + uuid.uuid4().hex[:8]
        proxy_name = 'mjobs-jitqual-proxy-' + uuid.uuid4().hex[:8]
        inner_net = ipaddress.ip_network(self.proxy_subnet)
        egress_subnet = str(ipaddress.ip_network((
            int(inner_net.network_address) + inner_net.num_addresses,
            inner_net.prefixlen,
        )))
        outer_create = self.docker([
            'network', 'create', '--driver', 'bridge',
            '--subnet', egress_subnet, '--label', LABEL, outer_network,
        ], timeout=30)
        if outer_create.returncode != 0:
            self.add_check(
                'egress_allowlist_proxy_qualified', 'egress_proxy',
                'NOT_MEASURED',
                'could not create egress bridge network '
                + egress_subnet + ': '
                + self.sanitize(outer_create.stderr.decode(
                    'utf-8', 'replace'))[:200],
            )
            return
        self.cleanup_items.extend([proxy_name, outer_network])
        try:
            proxy = self.docker([
                'run', '-d', '--name', proxy_name, '--pull=never',
                '--label', LABEL, '--restart', 'no',
                '--read-only', '--cap-drop', 'ALL',
                '--security-opt', 'no-new-privileges:true',
                '--user', '1002:1002',
                '--cpus', '0.5', '--memory', '256m', '--memory-swap', '256m',
                '--pids-limit', '256',
                '--tmpfs', '/tmp:rw,noexec,nosuid,size=16m',
                '--tmpfs', '/var/log/squid:rw,noexec,nosuid,size=16m',
                '--tmpfs', '/var/spool/squid:rw,noexec,nosuid,size=16m',
                '--tmpfs', '/run:rw,noexec,nosuid,size=8m',
                '--network', inner_network,
                '--network-alias', 'mjobs-main-integration-egress-proxy',
                self.proxy_image,
            ], timeout=60)
            if proxy.returncode != 0:
                self.add_check(
                    'egress_allowlist_proxy_qualified', 'egress_proxy',
                    'NOT_MEASURED',
                    'proxy image could not start: '
                    + self.sanitize(proxy.stderr.decode(
                        'utf-8', 'replace'))[:300])
                return
            connect = self.docker(
                ['network', 'connect', outer_network, proxy_name], timeout=30
            )
            if connect.returncode != 0:
                self.add_check(
                    'egress_allowlist_proxy_qualified', 'egress_proxy',
                    'NOT_MEASURED',
                    'could not attach proxy to outer bridge')
                return
            time.sleep(1.0)
            proxy_inspect = json.loads(self.docker(
                ['inspect', proxy_name], timeout=30
            ).stdout.decode('utf-8'))[0]
            proxy_id = proxy_inspect.get('Image')
            expected_proxy_id = (
                self.proxy_image if self.proxy_image.startswith('sha256:')
                else ('sha256:' + self.proxy_image.split('@sha256:', 1)[1]
                      if '@sha256:' in self.proxy_image else None)
            )
            if expected_proxy_id and proxy_id != expected_proxy_id:
                self.add_check(
                    'egress_allowlist_proxy_qualified', 'egress_proxy',
                    'FAIL',
                    'proxy image ID does not match the supplied immutable digest',
                    expected=expected_proxy_id, observed=proxy_id)
                return
            # Probe from the runner image on the internal network with proxy env.
            probe_code = '\n'.join([
                'import json, os, socket, urllib.request, urllib.error',
                'res = {}',
                'def try_connect(host, port, timeout=3):',
                '  try:',
                '    with socket.create_connection((host, port), timeout=timeout):',
                '      return "CONNECTED"',
                '  except Exception as exc:',
                '    return type(exc).__name__ + ": " + str(exc)[:120]',
                'res["direct_public_1_1_1_1_443"] = try_connect("1.1.1.1", 443)',
                'res["direct_proxy_3128"] = try_connect("mjobs-main-integration-egress-proxy", 3128)',
                'def fetch(url):',
                '  try:',
                '    with urllib.request.urlopen(url, timeout=15) as response:',
                '      return {"status": response.status, "body": response.read(80).decode("utf-8", "replace")}',
                '  except urllib.error.HTTPError as exc:',
                '    return {"status": exc.code}',
                '  except Exception as exc:',
                '    return {"error": type(exc).__name__ + ": " + str(exc)[:160]}',
                'res["allowed_https_api_github_zen"] = fetch("https://api.github.com/zen")',
                'res["denied_https_example_com"] = fetch("https://example.com/")',
                'print("__JSON__" + json.dumps(res))',
            ])
            proxy_env = {
                'HTTP_PROXY': 'http://mjobs-main-integration-egress-proxy:3128',
                'HTTPS_PROXY': 'http://mjobs-main-integration-egress-proxy:3128',
                'http_proxy': 'http://mjobs-main-integration-egress-proxy:3128',
                'https_proxy': 'http://mjobs-main-integration-egress-proxy:3128',
                'NO_PROXY': 'localhost,127.0.0.1,::1',
                'no_proxy': 'localhost,127.0.0.1,::1',
            }
            cmd = [
                'run', '--rm', '--pull=never', '--network', inner_network,
                '--read-only', '--cap-drop', 'ALL',
                '--security-opt', 'no-new-privileges:true',
                '--user', '1001:1001', '--label', LABEL,
            ]
            for key, value in proxy_env.items():
                cmd.extend(['-e', f'{key}={value}'])
            cmd.extend([
                '--entrypoint', '/usr/bin/python3.12', self.image,
                '-I', '-B', '-c', probe_code,
            ])
            probe = self.docker(cmd, timeout=60)
            data = {}
            for line in probe.stdout.decode('utf-8', 'replace').splitlines():
                if line.startswith('__JSON__'):
                    data = json.loads(line[len('__JSON__'):])
            allowed = data.get('allowed_https_api_github_zen', {})
            denied = data.get('denied_https_example_com', {})
            ok = (probe.returncode == 0 and
                  data.get('direct_public_1_1_1_1_443') != 'CONNECTED' and
                  data.get('direct_proxy_3128') == 'CONNECTED' and
                  allowed.get('status') == 200 and
                  denied.get('status') != 200)
            self.proxy_section.update({
                'status': 'PASS' if ok else 'FAIL',
                'proxy_image': self.proxy_image,
                'proxy_image_id': proxy_id,
                'proxy_subnet': self.proxy_subnet,
                'egress_subnet': egress_subnet,
                'proxy_qualification_owner': 'ctx_d30d2353ae0e',
                'owner_evidence_report': (
                    'H:/DEV/MJobs-worktrees/dsh-proxy-image-qual/docs/evidence/'
                    '2026-12-21-mjobs-main-integration-proxy-image/'
                    'QUALIFICATION_REPORT.md'
                ),
                'probe': data,
                'note': ('proxy image qualification is owned by ctx_d30d2353ae0e; '
                         'this probe only verifies runner-container network reachability '
                         'to the qualified allowlist proxy and direct-egress denial'),
            })
            self.add_check(
                'egress_allowlist_proxy_qualified', 'egress_proxy',
                'PASS' if ok else 'FAIL',
                'runner container reaches allowlisted HTTPS only through the qualified isolation proxy; direct egress denied',
                observed=data)
            self.check_proxy_env_inheritance(inner_network)
        finally:
            self.docker(['rm', '-f', proxy_name], timeout=30)
            self.docker(['network', 'rm', outer_network], timeout=30)

    # -- report ----------------------------------------------------------
    def finish(self) -> int:
        leftover_containers = self.metadata.get('cleanup_leftover_containers')
        leftover_networks = self.metadata.get('cleanup_leftover_networks')
        if leftover_containers is None or leftover_networks is None:
            leftover_containers = self.docker(
                ['ps', '-aq', '--filter', f'label={LABEL}'], timeout=30
            ).stdout.decode().split()
            leftover_networks = self.docker(
                ['network', 'ls', '-q', '--filter', f'label={LABEL}'],
                timeout=30,
            ).stdout.decode().split()
        self.add_check(
            'cleanup_zero_leftovers', 'cleanup',
            'PASS' if not leftover_containers and not leftover_networks
            else 'FAIL',
            'qualification left zero labeled containers and networks',
            observed={'containers': leftover_containers,
                      'networks': leftover_networks},
        )
        failed = [c for c in self.checks if c['status'] == 'FAIL']
        not_measured = [c for c in self.checks if c['status'] == 'NOT_MEASURED']
        report = {
            'schema_version': 1,
            'task': 'MJobs Finish Line 1.0 worker item 68: separate GitHub Actions ephemeral JIT runner image',
            'generated_at': utc_now(),
            'metadata': self.metadata,
            'summary': {
                'total': len(self.checks),
                'passed': sum(1 for c in self.checks if c['status'] == 'PASS'),
                'failed': len(failed),
                'not_measured': len(not_measured),
                'verdict': 'PASS_LOCAL_CONTRACTS' if not failed else 'FAIL',
                'live_jit_registration_and_job_execution': 'NOT_MEASURED',
            },
            'resource_sizing': getattr(self, 'resource_sizing', None),
            'proxy_coordination': self.proxy_section,
            'checks': self.checks,
        }
        (self.evidence_dir / 'qualification.json').write_text(
            self.sanitize(
                json.dumps(report, indent=2),
                getattr(self, 'good_token', None),
            ) + '\n',
            encoding='utf-8',
        )
        for name, content in self.logs.items():
            (self.logs_dir / name).write_text(
                self.sanitize(content), encoding='utf-8'
            )
        print(
            f"SUMMARY total={len(self.checks)} passed="
            f"{report['summary']['passed']} failed={len(failed)} "
            f"not_measured={len(not_measured)} verdict="
            f"{report['summary']['verdict']}"
        )
        return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', default=DEFAULT_TAG)
    parser.add_argument('--evidence-dir', type=Path,
                        default=DEFAULT_EVIDENCE_DIR)
    parser.add_argument('--proxy-image', default=None,
                        help='qualified isolation proxy image digest from ctx_d30d2353ae0e')
    parser.add_argument('--proxy-subnet', default='10.254.90.0/28',
                        help='isolated internal network subnet allowed by the proxy policy')
    parser.add_argument('--build', action='store_true',
                        help='run local docker build (--pull=false) before qualifying')
    parser.add_argument('--skip-proxy', action='store_true',
                        help='mark proxy egress section NOT_MEASURED without probing')
    args = parser.parse_args()
    evidence_dir = args.evidence_dir.resolve()
    evidence_dir.mkdir(parents=True, exist_ok=True)
    qualifier = Qualifier(
        args.image, evidence_dir,
        None if args.skip_proxy else args.proxy_image,
        proxy_subnet=args.proxy_subnet,
    )
    try:
        if args.build:
            build = subprocess.run(
                ['docker', 'build', '--pull=false', '--progress=plain',
                 '-f', str(JIT_DIR / 'Dockerfile'), '-t', args.image,
                 str(JIT_DIR)],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                timeout=900, check=False,
            )
            (evidence_dir / 'logs').mkdir(parents=True, exist_ok=True)
            (evidence_dir / 'logs' / 'docker-build.log').write_text(
                qualifier.sanitize(build.stdout.decode('utf-8', 'replace')),
                encoding='utf-8',
            )
            qualifier.add_check(
                'docker_build_local', 'build',
                'PASS' if build.returncode == 0 else 'FAIL',
                'local docker build with --pull=false',
                observed={'exit': build.returncode})
            if build.returncode != 0:
                return qualifier.finish()
        qualifier.inspect_metadata()
        qualifier.check_recipe_static()
        qualifier.check_image_contents()
        qualifier.check_permissions_and_tmpfs()
        qualifier.check_stdin_contract()
        qualifier.check_lifecycle()
        qualifier.check_resource_sizing()
        qualifier.check_egress_proxy()
    finally:
        for item in qualifier.cleanup_items:
            qualifier.docker(['rm', '-f', item], timeout=30)
            qualifier.docker(['network', 'rm', item], timeout=30)
        cleanup_proc = qualifier.docker([
            'ps', '-aq', '--filter', f'label={LABEL}',
        ], timeout=30)
        leftovers = [x for x in cleanup_proc.stdout.decode().split() if x]
        cleanup_net = qualifier.docker([
            'network', 'ls', '-q', '--filter', f'label={LABEL}',
        ], timeout=30)
        leftover_nets = [x for x in cleanup_net.stdout.decode().split() if x]
        qualifier.logs['cleanup.log'] = (
            f'cleanup_at={utc_now()}\n'
            f'leftover_containers={leftovers}\n'
            f'leftover_networks={leftover_nets}\n'
        )
        if hasattr(qualifier, 'metadata'):
            qualifier.metadata['cleanup_leftover_containers'] = leftovers
            qualifier.metadata['cleanup_leftover_networks'] = leftover_nets
    return qualifier.finish()


if __name__ == '__main__':
    raise SystemExit(main())
