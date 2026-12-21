#!/usr/bin/env python3
"""Read-only qualification of the existing mjobs-main-integration:e39331a
image's stdin-only JIT entrypoint contract (Orca item 68 redirect).

No image build/pull/push, live registration, secrets, host settings or live
runner are used. All containers/networks are disposable, labeled, bounded and
removed; synthetic JIT fixtures are generated fresh in memory and redacted
from saved evidence.
"""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_IMAGE = 'mjobs-main-integration:e39331a'
EXPECTED_IMAGE_ID = (
    'sha256:20700fe77dabb072a0cb49c723e54b9a26c2057c20416843063a72995445aaf2'
)
EXPECTED_PROXY_DIGEST = (
    'sha256:6bb2d7bd4c23c94b766555bdbec81a197fa1c0e936368ae288385c986d5908b3'
)
PROXY_REF = (
    'mjobs-main-integration-proxy@' + EXPECTED_PROXY_DIGEST
)
DEFAULT_EVIDENCE_DIR = (
    ROOT / 'docs' / 'evidence'
    / '2026-12-21-existing-e39331a-jit-entrypoint-verification'
)
LABEL = 'io.mjobs.existing-jit-verification=20261221'
JIT_ENTRYPOINT = '/usr/local/bin/mjobs-entrypoint.sh'
FIXTURE_ENTRYPOINT = '/usr/local/bin/fixtures-entrypoint.sh'
NORMALIZE = '/opt/mjobs/normalize_jit.py'
RUNNER_ROOT = '/var/lib/mjobs-runner/runner'


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def b64_json(value: object) -> str:
    return base64.b64encode(
        json.dumps(value, separators=(',', ':')).encode('utf-8')
    ).decode('ascii')


def b64_uint(value: int) -> str:
    length = max(1, (value.bit_length() + 7) // 8)
    return base64.b64encode(value.to_bytes(length, 'big')).decode('ascii')


def redact_env(entries: list[str]) -> list[str]:
    """Keep env metadata useful without committing key/hash-like values."""
    redacted: list[str] = []
    for item in entries:
        key, sep, _value = str(item).partition('=')
        upper = key.upper()
        if sep and any(token in upper for token in (
                'KEY', 'TOKEN', 'SECRET', 'PASSWORD', 'SHA')):
            redacted.append(f'{key}=[REDACTED]')
        else:
            redacted.append(str(item))
    return redacted


def make_fixture(
    *,
    marker: str,
    ephemeral: str = 'False',
    disable_update: str = 'False',
    include_credentials: bool = True,
    include_rsa: bool = True,
    include_server: bool = True,
    agent_name: str = 'synthetic-existing-jit',
    extra_outer: dict[str, str] | None = None,
) -> str:
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    nums = key.private_numbers()
    pub = nums.public_numbers
    rsa_params = {
        'd': b64_uint(nums.d),
        'dp': b64_uint(nums.dmp1),
        'dq': b64_uint(nums.dmq1),
        'exponent': b64_uint(pub.e),
        'inverseQ': b64_uint(nums.iqmp),
        'modulus': b64_uint(pub.n),
        'p': b64_uint(nums.p),
        'q': b64_uint(nums.q),
    }
    runner: dict[str, object] = {
        'AgentId': '1',
        'AgentName': agent_name,
        'DisableUpdate': disable_update,
        'Ephemeral': ephemeral,
        'PoolId': '1',
        'PoolName': None,
        'WorkFolder': '_work',
    }
    if include_server:
        runner['ServerUrl'] = 'https://127.0.0.1:9/'
    outer: dict[str, str] = {'.runner': b64_json(runner)}
    if include_credentials:
        outer['.credentials'] = b64_json({
            'Scheme': 'OAuth',
            'Data': {
                'ClientId': '00000000-0000-0000-0000-000000000000',
                'AuthorizationUrl': 'https://127.0.0.1:9/',
                'ServerUrl': 'https://127.0.0.1:9/',
                'GitHubUrl': 'https://127.0.0.1:9/',
                'Token': marker,
            },
        })
    if include_rsa:
        outer['.credentials_rsaparams'] = b64_json(rsa_params)
    if extra_outer:
        outer.update(extra_outer)
    return base64.b64encode(
        json.dumps(outer, separators=(',', ':')).encode('utf-8')
    ).decode('ascii')


class Verifier:
    def __init__(self, image: str, evidence_dir: Path, proxy_image: str):
        self.image = image
        self.evidence_dir = evidence_dir
        self.logs_dir = evidence_dir / 'logs'
        self.proxy_image = proxy_image
        self.proxy_digest = (
            proxy_image.split('@', 1)[1] if '@' in proxy_image else None
        )
        self.marker = 'synthetic-existing-jit-cred-' + secrets.token_hex(16)
        self.checks: list[dict[str, object]] = []
        self.logs: dict[str, str] = {}
        self.metadata: dict[str, object] = {}
        self.cleanup_items: list[str] = []
        self.measurements: dict[str, object] = {}
        self.proxy_section: dict[str, object] = {}
        self.good_token = ''
        self.logs_dir.mkdir(parents=True, exist_ok=True)

    def sanitize(self, text: object, raw_token: str = '') -> str:
        value = str(text)
        if self.marker:
            value = value.replace(self.marker, '[REDACTED-SYNTHETIC]')
        if raw_token:
            value = value.replace(raw_token, '[REDACTED-JIT-TOKEN]')
        return value

    def add(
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
        self.logs['verification.log'] = (
            self.logs.get('verification.log', '') + self.sanitize(line) + '\n'
        )
        print(line)

    def docker(
        self,
        args: list[str],
        *,
        input_data: bytes | None = None,
        timeout: int = 180,
    ) -> subprocess.CompletedProcess:
        return subprocess.run(
            ['docker', *args],
            input=input_data,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )

    def run_container(
        self,
        args: list[str],
        *,
        input_data: bytes | None = None,
        read_only: bool = True,
        tmpfs: list[str] | None = None,
        network: str = 'none',
        entrypoint: str = JIT_ENTRYPOINT,
        env: dict[str, str] | None = None,
        timeout: int = 120,
        extra: list[str] | None = None,
    ) -> subprocess.CompletedProcess:
        cmd = [
            'run', '--rm', '--pull=never', '-i',
            '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges:true',
            '--pids-limit', '512', '--cpus', '1',
            '--memory', '2g', '--memory-swap', '2g',
            '--user', '1001:1001', '--label', LABEL,
            '--network', network,
        ]
        if read_only:
            cmd.append('--read-only')
        for mount in tmpfs or []:
            cmd.extend(['--tmpfs', mount])
        for key, value in (env or {}).items():
            cmd.extend(['-e', f'{key}={value}'])
        if entrypoint:
            cmd.extend(['--entrypoint', entrypoint])
        if extra:
            cmd.extend(extra)
        cmd.append(self.image)
        return self.docker(cmd + args, input_data=input_data, timeout=timeout)

    # -- sections --------------------------------------------------------
    def inspect_metadata(self) -> None:
        info = json.loads(self.docker(
            ['image', 'inspect', self.image], timeout=30
        ).stdout.decode('utf-8'))[0]
        config = info.get('Config', {})
        image_id = info.get('Id')
        repo_digests = info.get('RepoDigests', [])
        hashes_code = (
            'import hashlib,json,pathlib;'
            'files=["/usr/local/bin/mjobs-entrypoint.sh",'
            '"/opt/mjobs/normalize_jit.py",'
            '"/var/lib/mjobs-runner/runner/run.sh",'
            '"/var/lib/mjobs-runner/runner/run-helper.sh.template",'
            '"/var/lib/mjobs-runner/runner/bin/Runner.Listener",'
            '"/var/lib/mjobs-runner/runner/externals/node24/bin/node",'
            '"/usr/local/bin/fixtures-entrypoint.sh"];'
            'print("__JSON__"+json.dumps({f:'
            'hashlib.sha256(pathlib.Path(f).read_bytes()).hexdigest()'
            ' for f in files}))'
        )
        hashes_proc = self.run_container(
            ['-I', '-c', hashes_code], read_only=True,
            entrypoint='/usr/bin/python3.12', timeout=60,
        )
        hashes = {}
        for line in hashes_proc.stdout.decode('utf-8', 'replace').splitlines():
            if line.startswith('__JSON__'):
                hashes = json.loads(line[len('__JSON__'):])
        self.metadata = {
            'generated_at': utc_now(),
            'image_tag': self.image,
            'image_local_id': image_id,
            'image_identity_note': (
                'Local image ID/digest is sha256:20700fe7...; Docker inspect '
                'reported image_repo_digests as listed (local Docker store, '
                'never pushed/registered). Verification consumes the local '
                'image tag mjobs-main-integration:e39331a and checks the local '
                'Image ID; no registry reference is synthesized.'
                if repo_digests else
                'Local Docker image ID only; image_repo_digests is empty. '
                'Do not synthesize a repository reference.'
            ),
            'expected_image_id': EXPECTED_IMAGE_ID,
            'image_created': info.get('Created'),
            'image_size_bytes': info.get('Size'),
            'image_layers': len(info.get('RootFS', {}).get('Layers', [])),
            'image_repo_digests': repo_digests,
            'image_user': config.get('User'),
            'image_workdir': config.get('WorkingDir'),
            'image_entrypoint': config.get('Entrypoint'),
            'image_cmd': config.get('Cmd'),
            'image_env': redact_env(config.get('Env', [])),
            'image_volumes': config.get('Volumes'),
            'image_exposed_ports': config.get('ExposedPorts'),
            'script_hashes': hashes,
            'proxy_image_argument': self.proxy_image,
            'expected_proxy_digest': EXPECTED_PROXY_DIGEST,
        }
        checks = [
            ('image_id_matches_authoritative_digest',
             image_id == EXPECTED_IMAGE_ID,
             'image content ID is the authoritative redirect digest',
             {'expected': EXPECTED_IMAGE_ID, 'observed': image_id}),
            ('image_user_1001_1001', config.get('User') == '1001:1001',
             'image default user is 1001:1001', config.get('User')),
            ('image_default_entrypoint_fixtures',
             config.get('Entrypoint') == [FIXTURE_ENTRYPOINT],
             'default entrypoint is fixtures-entrypoint.sh (starts PG/Redis then execs JIT entrypoint)',
             config.get('Entrypoint')),
            ('image_no_volumes_or_ports',
             not config.get('Volumes') and not config.get('ExposedPorts'),
             'image declares no volumes or exposed ports',
             {'volumes': config.get('Volumes'),
              'ports': config.get('ExposedPorts')}),
            ('image_env_no_jit_input',
             not any(str(item).upper().startswith('ACTIONS_RUNNER_INPUT_')
                     for item in config.get('Env', [])),
            'image environment has no ACTIONS_RUNNER_INPUT_* value',
            redact_env(config.get('Env', []))),
            ('image_has_jit_entrypoint_and_normalizer',
             hashes.get('/usr/local/bin/mjobs-entrypoint.sh') ==
             'c8a48136c5ac1500f4f836ff8de98fcc2956b68b4d00bec70f5e00deeca82beb'
             and hashes.get('/opt/mjobs/normalize_jit.py') ==
             'fa069fee53a33cfcdd8581ed678365241e3bce24a24ed2c2060d622d8d5d4a5d',
             'existing JIT entrypoint and normalize_jit.py hashes match',
             {k: v for k, v in hashes.items()
              if 'mjobs-entrypoint' in k or 'normalize_jit' in k}),
            ('image_runner_version_and_hashes',
             hashes.get(
                 '/var/lib/mjobs-runner/runner/bin/Runner.Listener') ==
             '73b6a2795e74e051cd8e4956c742fd820012eff7d3253d4fa1a459f4d2653335',
             'actions/runner Listener binary hash matches 2.339.1 base',
             hashes),
        ]
        for check_id, ok, detail, observed in checks:
            self.add(check_id, 'image_metadata',
                     'PASS' if ok else 'FAIL', detail, observed=observed)
        # System/security inspection in read-only no-network container.
        code = '\n'.join([
            'import json, os, pathlib, stat, subprocess',
            'res = {}',
            'res["uid"] = os.getuid()',
            'res["gid"] = os.getgid()',
            'res["groups"] = os.getgroups()',
            'res["docker_sock"] = os.path.exists("/var/run/docker.sock")',
            'res["docker_cli"] = os.path.exists("/usr/local/bin/docker")',
            'res["root_readable"] = bool(os.access("/root", os.R_OK))',
            'res["sudo_present"] = any(os.path.exists(p) for p in ["/usr/bin/sudo", "/bin/sudo"])',
            'res["git_remote_count"] = len(subprocess.run(["git", "-C", "/opt/mjobs-main-integration/source", "remote"], capture_output=True, text=True).stdout.splitlines())',
            'res["baked_runner_files"] = {p: os.path.exists(p) for p in [',
            '  "/var/lib/mjobs-runner/runner/.runner",',
            '  "/var/lib/mjobs-runner/runner/.credentials",',
            '  "/var/lib/mjobs-runner/runner/.credentials_rsaparams",',
            '  "/var/lib/mjobs-runner/runner/_work",',
            '  "/var/lib/mjobs-runner/runner/_diag"]}',
            'res["writes"] = {}',
            'for p in ["/etc/x", "/var/lib/mjobs-runner/runner/x", "/opt/mjobs/x"]:',
            '  try:',
            '    pathlib.Path(p).write_text("x"); res["writes"][p] = "WRITE_OK"',
            '  except OSError as exc: res["writes"][p] = type(exc).__name__',
            'res["mounts"] = {l.split()[1]: {"fstype": l.split()[2], "opts": l.split()[3]} for l in pathlib.Path("/proc/mounts").read_text().splitlines() if len(l.split()) >= 4 and l.split()[1] in ["/", "/tmp", "/var/lib/mjobs-runner", "/var/lib/mjobs-runner/runner"]}',
            'print("__JSON__"+json.dumps(res))',
        ])
        proc = self.run_container(
            ['-I', '-c', code], read_only=True,
            entrypoint='/usr/bin/python3.12', timeout=60,
        )
        data = {}
        for line in proc.stdout.decode('utf-8', 'replace').splitlines():
            if line.startswith('__JSON__'):
                data = json.loads(line[len('__JSON__'):])
        self.logs['image-inspection.json'] = json.dumps(data, indent=2)
        self.metadata['readonly_inspection'] = data
        self.add('readonly_nonroot_uid', 'isolation',
                 'PASS' if data.get('uid') == 1001 and data.get('gid') == 1001
                 else 'FAIL', 'default process is uid=1001 gid=1001',
                 observed={'uid': data.get('uid'), 'gid': data.get('gid')})
        self.add('readonly_no_docker_socket', 'isolation',
                 'PASS' if not data.get('docker_sock') else 'FAIL',
                 'no Docker socket present (Docker CLI binary present: '
                 + str(data.get('docker_cli')) + ')')
        self.add('readonly_no_baked_runner_config', 'isolation',
                 'PASS' if not any(data.get('baked_runner_files', {}).values())
                 else 'FAIL', 'no .runner/.credentials*/_work/_diag baked',
                 observed=data.get('baked_runner_files'))
        self.add('readonly_rootfs_writes_denied', 'isolation',
                 'PASS' if all(v == 'OSError'
                               for v in data.get('writes', {}).values())
                 else 'FAIL', 'rootfs writes denied under --read-only',
                 observed=data.get('writes'))
        mounts = data.get('mounts', {})
        self.add('readonly_rootfs_mount_is_ro', 'isolation',
                 'PASS' if 'ro' in str(mounts.get('/', {}).get('opts', '')).split(',')
                 else 'FAIL', '/ is mounted ro', observed=mounts.get('/'))

    def check_stdin_contract(self) -> None:
        good = make_fixture(marker=self.marker)
        self.good_token = good
        cases: list[tuple[str, bytes, int, dict]] = [
            ('stdin_empty_fails_closed', b'', 1, {}),
            ('stdin_whitespace_fails_closed', b' \r\n\t', 1, {}),
            ('stdin_malformed_base64', b'not base64 !!!', 1, {}),
            ('stdin_base64_non_json', base64.b64encode(b'not-json'), 1, {}),
            ('stdin_base64_json_array', base64.b64encode(b'[]'), 1, {}),
            ('stdin_missing_runner',
             base64.b64encode(json.dumps({
                 '.credentials': b64_json({'Scheme': 'OAuth'}),
             }).encode()), 1, {}),
            ('stdin_runner_bad_base64',
             base64.b64encode(json.dumps({
                 '.runner': 'not-base64!!!',
                 '.credentials': b64_json({'Scheme': 'OAuth'}),
             }).encode()), 1, {}),
            ('stdin_oversized_1mib',
             b'A' * (1024 * 1024), 1, {}),
            ('argv_jit_not_accepted', b'', 1,
             {'args': ['--jitconfig', good]}),
            ('env_jit_not_accepted_as_stdin', b'', 1,
             {'env': {'ACTIONS_RUNNER_INPUT_JITCONFIG': good}}),
        ]
        for case_id, payload, expected_exit, options in cases:
            if isinstance(payload, str):
                payload = payload.encode('ascii')
            # Use a writable rootfs for inputs that reach run.sh; read-only
            # rootfs causes the known run.sh cp failure before any runner start.
            proc = self.run_container(
                options.get('args', []),
                input_data=payload,
                read_only=False,
                entrypoint=JIT_ENTRYPOINT,
                env=options.get('env'),
                timeout=30,
            )
            out = proc.stdout.decode('utf-8', 'replace')
            err = proc.stderr.decode('utf-8', 'replace')
            leaked = (self.marker in out or self.marker in err or
                      good in out + err)
            ok = proc.returncode == expected_exit and not leaked
            self.add(case_id, 'stdin_contract', 'PASS' if ok else 'FAIL',
                     f'expected exit {expected_exit}, observed {proc.returncode}, no secret leaked',
                     expected=expected_exit,
                     observed={'exit': proc.returncode,
                               'leaked': bool(leaked),
                               'stdout': self.sanitize(out[:250], good),
                               'stderr': self.sanitize(err[:250], good)})
        # TTY refusal via pty inside the image.
        pty_code = '\n'.join([
            'import json, os, pty, subprocess',
            'm, s = pty.openpty()',
            'p = subprocess.run(["/usr/local/bin/mjobs-entrypoint.sh"], stdin=s,',
            '  stdout=subprocess.PIPE, stderr=subprocess.PIPE)',
            'os.close(m); os.close(s)',
            'print("__JSON__" + json.dumps({"returncode": p.returncode,',
            '  "stdout": p.stdout.decode("utf-8", "replace"),',
            '  "stderr": p.stderr.decode("utf-8", "replace")}))',
        ])
        proc = self.run_container(
            ['-I', '-c', pty_code], read_only=True,
            entrypoint='/usr/bin/python3.12', timeout=60,
        )
        data = {}
        for line in proc.stdout.decode('utf-8', 'replace').splitlines():
            if line.startswith('__JSON__'):
                data = json.loads(line[len('__JSON__'):])
        ok = (data.get('returncode') == 64 and
              'JIT config must be supplied on stdin' in data.get('stderr', ''))
        self.add('tty_stdin_refused', 'stdin_contract',
                 'PASS' if ok else 'FAIL',
                 'TTY stdin is refused with exit 64 and generic message',
                 observed={'returncode': data.get('returncode'),
                           'stderr': self.sanitize(data.get('stderr'))})

    def check_normalize_behavior(self) -> None:
        marker = self.marker
        code = '\n'.join([
            'import base64, json, importlib.util',
            'marker = ' + repr(marker),
            'spec = importlib.util.spec_from_file_location(',
            '  "normalize_jit", "/opt/mjobs/normalize_jit.py")',
            'mod = importlib.util.module_from_spec(spec)',
            'spec.loader.exec_module(mod)',
            'def b64j(v):',
            '  return base64.b64encode(json.dumps(v, separators=(",", ":")).encode()).decode()',
            'def wrap(runner, creds=True, extra=None):',
            '  outer = {".runner": b64j(runner)}',
            '  if creds: outer[".credentials"] = b64j({"Scheme": "OAuth", "Data": {"Token": marker}})',
            '  if extra: outer.update(extra)',
            '  return base64.b64encode(json.dumps(outer, separators=(",", ":")).encode()).decode()',
            'payloads = {',
            '  "false_flags": wrap({"AgentName": "synthetic-existing-jit", "ServerUrl": "https://127.0.0.1:9/", "Ephemeral": "False", "DisableUpdate": "False", "WorkFolder": "_work"}),',
            '  "missing_flags": wrap({"AgentName": "synthetic-existing-jit", "ServerUrl": "https://127.0.0.1:9/"}),',
            '  "extra_key": wrap({"AgentName": "synthetic-existing-jit", "ServerUrl": "https://127.0.0.1:9/"}, extra={"../escape": b64j({"x": 1})}),',
            '  "missing_credentials": wrap({"AgentName": "synthetic-existing-jit", "ServerUrl": "https://127.0.0.1:9/"}, creds=False),',
            '  "missing_server_url": wrap({"AgentName": "synthetic-existing-jit"}),',
            '}',
            'out = {}',
            'for name, token in payloads.items():',
            '  try:',
            '    norm = mod.normalize_jit_config(token)',
            '    outer = json.loads(base64.b64decode(norm))',
            '    runner = json.loads(base64.b64decode(outer[".runner"]))',
            '    lowered = {k.lower(): v for k, v in runner.items()}',
            '    out[name] = {"ok": True, "ephemeral": lowered.get("ephemeral"),',
            '      "disableupdate": lowered.get("disableupdate"),',
            '      "outer_keys": sorted(outer), "workfolder": lowered.get("workfolder")}',
            '  except Exception as exc:',
            '    out[name] = {"ok": False, "error": type(exc).__name__}',
            'big_runner = {"AgentName": "synthetic-existing-jit", "ServerUrl": "https://127.0.0.1:9/", "Pad": "A" * 90000}',
            'big_outer = {".runner": b64j(big_runner), ".credentials": b64j({})}',
            'big_token = base64.b64encode(json.dumps(big_outer, separators=(",", ":")).encode()).decode()',
            'try:',
            '  big_out = mod.normalize_jit_config(big_token)',
            '  out["oversized_90000_bytes"] = {"ok": True, "input_len": len(big_token), "output_len": len(big_out)}',
            'except Exception as exc:',
            '  out["oversized_90000_bytes"] = {"ok": False, "error": type(exc).__name__}',
            'print("__JSON__" + json.dumps(out))',
        ])
        proc = self.run_container(
            ['-I', '-c', code], read_only=True,
            entrypoint='/usr/bin/python3.12', timeout=60,
        )
        data = {}
        for line in proc.stdout.decode('utf-8', 'replace').splitlines():
            if line.startswith('__JSON__'):
                data = json.loads(line[len('__JSON__'):])
        self.logs['normalize-behavior.json'] = json.dumps(data, indent=2)
        false_flags = data.get('false_flags', {})
        self.add('normalize_forces_ephemeral_disableupdate',
                 'normalize_behavior',
                 'PASS' if (false_flags.get('ephemeral') is True and
                            false_flags.get('disableupdate') is True)
                 else 'FAIL',
                 'existing normalize_jit.py forces Ephemeral/DisableUpdate true',
                 observed=false_flags)
        missing_flags = data.get('missing_flags', {})
        self.add('normalize_adds_missing_flags_lowercase',
                 'normalize_behavior',
                 'PASS' if (missing_flags.get('ephemeral') is True and
                            missing_flags.get('disableupdate') is True)
                 else 'FAIL',
                 'existing normalize_jit.py adds ephemeral/disableUpdate when absent',
                 observed=missing_flags)
        extra = data.get('extra_key', {})
        self.add('normalize_accepts_extra_outer_keys_gap',
                 'normalize_behavior',
                 'PASS' if (extra.get('ok') is True and
                            '../escape' in extra.get('outer_keys', []))
                 else 'FAIL',
                 'GAP: normalize_jit.py preserves arbitrary outer config filenames (no allowlist/path-traversal rejection); runner writes each key under its root',
                 observed=extra)
        missing_cred = data.get('missing_credentials', {})
        self.add('normalize_accepts_missing_credentials_gap',
                 'normalize_behavior',
                 'PASS' if missing_cred.get('ok') is True else 'FAIL',
                 'GAP: normalize_jit.py only requires .runner; missing .credentials passes normalization and fails later in runner',
                 observed=missing_cred)
        missing_server = data.get('missing_server_url', {})
        self.add('normalize_accepts_missing_server_url_gap',
                 'normalize_behavior',
                 'PASS' if missing_server.get('ok') is True else 'FAIL',
                 'GAP: normalize_jit.py does not require ServerUrl/non-empty .runner fields',
                 observed=missing_server)
        big = data.get('oversized_90000_bytes', {})
        self.add('normalize_unbounded_stdin_gap', 'normalize_behavior',
                 'PASS' if big.get('ok') is True and
                 big.get('input_len', 0) > 65536 else 'FAIL',
                 'GAP: normalize_jit.py reads unbounded stdin (no size cap; 90KB+ valid config accepted)',
                 observed=big)

    def check_readonly_and_tmpfs(self) -> None:
        good = self.good_token.encode('ascii')
        # 1. direct JIT entrypoint with read-only rootfs (no writable runner dir)
        proc = self.run_container(
            [], input_data=good, read_only=True,
            entrypoint=JIT_ENTRYPOINT, timeout=30,
        )
        out = proc.stdout.decode('utf-8', 'replace')
        err = proc.stderr.decode('utf-8', 'replace')
        combined = out + err
        self.logs['readonly-rootfs-direct.log'] = self.sanitize(
            f'exit={proc.returncode}\nstdout:\n{out}\nstderr:\n{err}', self.good_token
        )
        failed_to_start = (
            'Read-only file system' in combined or
            'run-helper.sh: No such file or directory' in combined
        )
        self.add('readonly_rootfs_direct_jit_fails_misleading_exit',
                 'readonly_tmpfs',
                 'PASS' if (proc.returncode == 0 and failed_to_start and
                            'Exiting runner...' in out)
                 else 'FAIL',
                 'GAP: under --read-only rootfs run.sh cannot create run-helper.sh; entrypoint prints cp error then exits 0 without starting Runner.Listener',
                 observed={'exit': proc.returncode,
                           'failed_to_start': failed_to_start,
                           'stdout': self.sanitize(out[:300]),
                           'stderr': self.sanitize(err[:300])})
        # 2. tmpfs mounted over baked runner dir hides runner installation.
        proc = self.run_container(
            [], input_data=good, read_only=True,
            tmpfs=['/var/lib/mjobs-runner/runner:rw,nosuid,nodev,exec,uid=1001,gid=1001,mode=0700,size=64m'],
            entrypoint=JIT_ENTRYPOINT, timeout=30,
        )
        out = proc.stdout.decode('utf-8', 'replace')
        err = proc.stderr.decode('utf-8', 'replace')
        self.logs['tmpfs-over-runner.log'] = self.sanitize(
            f'exit={proc.returncode}\nstdout:\n{out}\nstderr:\n{err}', self.good_token
        )
        hides = (
            'run.sh' in err or 'No such file or directory' in err or
            proc.returncode != 0
        )
        self.add('tmpfs_over_runner_dir_hides_baked_runner',
                 'readonly_tmpfs',
                 'PASS' if hides else 'FAIL',
                 'GAP: mounting tmpfs at /var/lib/mjobs-runner/runner hides baked run.sh/bin/externals and cannot satisfy writable runner dir contract',
                 observed={'exit': proc.returncode,
                           'stdout': self.sanitize(out[:200]),
                           'stderr': self.sanitize(err[:200])})
        # 3. fixture-only workload path under read-only + tmpfs /tmp.
        fixture_script = (
            'echo FIXTURE_SCRIPT_OK\n'
            '/usr/lib/postgresql/17/bin/pg_isready -h 127.0.0.1 -U mjobs\n'
            'redis-cli ping\n'
        ).encode('utf-8')
        proc = self.run_container(
            ['--fixture-only', '/dev/stdin'],
            input_data=fixture_script,
            read_only=True,
            tmpfs=['/tmp:rw,nosuid,nodev,exec,uid=1001,gid=1001,mode=0700,size=768m'],
            entrypoint=FIXTURE_ENTRYPOINT, timeout=120,
        )
        out = proc.stdout.decode('utf-8', 'replace')
        err = proc.stderr.decode('utf-8', 'replace')
        self.logs['fixture-only-readonly.log'] = (
            f'exit={proc.returncode}\nstdout:\n{out}\nstderr:\n{err}'
        )
        ok = (
            proc.returncode == 0 and 'FIXTURE_SCRIPT_OK' in out and
            'accepting connections' in out and
            ('PONG' in out or 'unknown command' in out)
        )
        self.add('fixture_only_readonly_tmpfs_tmp_feasible',
                 'readonly_tmpfs', 'PASS' if ok else 'FAIL',
                 '--fixture-only workload path works on --read-only rootfs with tmpfs /tmp (PG17 + Redis start); default entrypoint starts fixtures before reading stdin',
                 observed={'exit': proc.returncode,
                           'stdout': out[-500:],
                           'stderr': err[-300:]})
        # 4. default entrypoint (fixture entrypoint) with read-only rootfs and
        # valid JIT stdin fails at run.sh write after starting PG/Redis.
        proc = self.run_container(
            [], input_data=good, read_only=True,
            tmpfs=['/tmp:rw,nosuid,nodev,exec,uid=1001,gid=1001,mode=0700,size=768m'],
            entrypoint=FIXTURE_ENTRYPOINT, timeout=120,
        )
        out = proc.stdout.decode('utf-8', 'replace')
        err = proc.stderr.decode('utf-8', 'replace')
        combined = out + err
        self.logs['readonly-rootfs-default-entrypoint.log'] = self.sanitize(
            f'exit={proc.returncode}\nstdout:\n{out}\nstderr:\n{err}',
            self.good_token,
        )
        self.add('default_entrypoint_startup_side_effect_note',
                 'readonly_tmpfs',
                 'PASS' if ('Read-only file system' in combined or
                            'run-helper.sh' in combined)
                 else 'FAIL',
                 'NOTE: default fixtures-entrypoint.sh starts PG17/Redis/7 DBs before reading JIT stdin; with --read-only it still cannot make runner dir writable; override --entrypoint to mjobs-entrypoint.sh to avoid fixture startup',
                 observed={'exit': proc.returncode,
                           'stdout_tail': self.sanitize(out[-300:]),
                           'stderr_tail': self.sanitize(err[-300:])})

    def _inspect_running_code(self, raw_token: str) -> str:
        return '\n'.join([
            'import json, os, pathlib, stat, subprocess',
            'marker = ' + repr(self.marker),
            'res = {}',
            'cmdlines = {}',
            'own_pid = str(os.getpid())',
            'for d in sorted(pathlib.Path("/proc").iterdir(), key=lambda p: p.name):',
            '  if not d.name.isdigit() or d.name == own_pid: continue',
            '  try: cmd = (d / "cmdline").read_bytes().replace(b"\\x00", b" ").decode("utf-8", "replace").strip()',
            '  except OSError: continue',
            '  if cmd: cmdlines[d.name] = cmd',
            'res["cmdlines"] = cmdlines',
            'res["listener_cmdlines"] = [c for c in cmdlines.values() if c.startswith("/var/lib/mjobs-runner/runner/bin/Runner.Listener run")]',
            'res["entrypoint_or_run_cmdlines"] = [c for c in cmdlines.values() if "run.sh" in c or "run-helper.sh" in c]',
            'res["listener_cmdline_has_marker"] = any(marker in c for c in cmdlines.values())',
            'def env_text(pid):',
            '  try: return pathlib.Path(f"/proc/{pid}/environ").read_bytes().decode("utf-8", "replace")',
            '  except OSError: return ""',
            'res["envs_with_jit_var"] = [pid for pid in cmdlines if "ACTIONS_RUNNER_INPUT_JITCONFIG" in env_text(pid)]',
            'res["envs_with_marker"] = [pid for pid in cmdlines if marker in env_text(pid)]',
            'runner = pathlib.Path("/var/lib/mjobs-runner/runner")',
            'settings = json.loads((runner / ".runner").read_text())',
            'lower = {k.lower(): v for k, v in settings.items()}',
            'res["runner_settings"] = settings',
            'res["ephemeral"] = lower.get("ephemeral")',
            'res["disableupdate"] = lower.get("disableupdate")',
            'res["workfolder"] = lower.get("workfolder")',
            'res["config_modes"] = {n: oct(stat.S_IMODE(os.stat(runner / n).st_mode)) for n in [".runner", ".credentials", ".credentials_rsaparams"] if (runner / n).exists()}',
            'res["credentials_has_marker"] = marker in (runner / ".credentials").read_text(errors="replace")',
            'diag = sorted((runner / "_diag").glob("Runner_*.log"))',
            'res["diag_file_count"] = len(diag)',
            'res["diag_first_lines"] = []',
            'for p in diag:',
            '  text = p.read_text(errors="replace")',
            '  for line in text.splitlines():',
            '    if "Removing env var" in line or "Env arg \'jitconfig\'" in line:',
            '      res["diag_first_lines"].append(line[:240])',
            'res["runner_dir_tmpfs"] = any(" /var/lib/mjobs-runner/runner tmpfs " in l for l in pathlib.Path("/proc/mounts").read_text().splitlines())',
            'res["rootfs_write_denied"] = False',
            'try: pathlib.Path("/tmp/jit-probe").write_text("x")',
            'except OSError: res["rootfs_write_denied"] = True',
            'res["runner_files_present"] = sorted(p.name for p in runner.iterdir() if p.name in [".runner", ".credentials", ".credentials_rsaparams", "_work", "_diag"])',
            'print("__JSON__" + json.dumps(res))',
        ])

    def check_runtime_lifecycle(self) -> None:
        good = self.good_token
        name = 'mjobs-jit-verify-' + uuid.uuid4().hex[:10]
        cmd = [
            'run', '--rm', '--pull=never', '--name', name, '--label', LABEL,
            '-i', '--cap-drop', 'ALL',
            '--security-opt', 'no-new-privileges:true',
            '--pids-limit', '512', '--cpus', '1',
            '--memory', '2g', '--memory-swap', '2g',
            '--user', '1001:1001', '--network', 'none',
            '--entrypoint', JIT_ENTRYPOINT, self.image,
        ]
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
            for _ in range(80):
                st = self.docker(['inspect', name], timeout=15)
                if st.returncode == 0:
                    try:
                        if json.loads(st.stdout.decode())[0]['State']['Running']:
                            running = True
                            break
                    except (ValueError, KeyError, IndexError):
                        pass
                if client.poll() is not None:
                    break
                time.sleep(0.25)
            if not running:
                raise RuntimeError('writable synthetic container did not stay running')
            time.sleep(2.0)
            inspect_exec = self.docker([
                'exec', '--user', '1001:1001', name,
                '/usr/bin/python3.12', '-I', '-c',
                self._inspect_running_code(good),
            ], timeout=60)
            data = {}
            for line in inspect_exec.stdout.decode('utf-8', 'replace').splitlines():
                if line.startswith('__JSON__'):
                    data = json.loads(line[len('__JSON__'):])
            # Host-side sanitized diag scan for raw token and marker.
            diag_exec = self.docker([
                'exec', '--user', '1001:1001', name,
                '/usr/bin/python3.12', '-I', '-c',
                'import pathlib; print("__DIAG__" + "\\n".join('
                'p.read_text(errors="replace") for p in sorted('
                'pathlib.Path("/var/lib/mjobs-runner/runner/_diag")'
                '.glob("Runner_*.log"))))',
            ], timeout=30)
            diag_text = diag_exec.stdout.decode('utf-8', 'replace')
            if diag_text.startswith('__DIAG__'):
                diag_text = diag_text[len('__DIAG__'):]
            data['raw_token_in_diag'] = good in diag_text
            data['marker_in_diag'] = self.marker in diag_text
            data['diag_removing_env_line'] = (
                "Removing env var: 'ACTIONS_RUNNER_INPUT_JITCONFIG'"
                in diag_text
            )
            data['diag_env_arg_masked'] = (
                "Env arg 'jitconfig': '***'" in diag_text
            )
            # Host inspect configuration.
            host = json.loads(self.docker(
                ['inspect', name], timeout=30
            ).stdout.decode('utf-8'))[0]
            hc = host.get('HostConfig', {})
            data['host'] = {
                'readonly_rootfs': hc.get('ReadonlyRootfs'),
                'user': host.get('Config', {}).get('User'),
                'network_mode': hc.get('NetworkMode'),
                'cap_drop': hc.get('CapDrop'),
                'binds': hc.get('Binds'),
                'volumes_from': hc.get('VolumesFrom'),
                'declared_tmpfs': sorted((hc.get('Tmpfs') or {}).keys()),
                'mount_count': len(host.get('Mounts', [])),
            }
            self.logs['writable-running-inspection.json'] = json.dumps(
                data, indent=2
            )
            checks = [
                ('normalize_forces_single_job_settings',
                 str(data.get('ephemeral')).lower() == 'true' and
                 str(data.get('disableupdate')).lower() == 'true' and
                 str(data.get('workfolder')).lower() == '_work',
                 'runner .runner has Ephemeral/DisableUpdate true and WorkFolder _work',
                 {'ephemeral': data.get('ephemeral'),
                  'disableUpdate': data.get('disableupdate'),
                  'workFolder': data.get('workfolder')}),
                ('runner_starts_standard_listener',
                 len(data.get('listener_cmdlines', [])) == 1,
                 'standard Runner.Listener run process started',
                 {'listener': data.get('listener_cmdlines')}),
                ('credential_config_0600_in_container_layer',
                 data.get('config_modes') == {
                     '.runner': '0o600', '.credentials': '0o600',
                     '.credentials_rsaparams': '0o600'},
                 'runner config files written 0600 by entrypoint umask 077',
                 data.get('config_modes')),
                ('jit_env_masked_and_removed_log',
                 data.get('diag_removing_env_line') is True and
                 data.get('diag_env_arg_masked') is True,
                 'runner log records env removal and masked jitconfig',
                 {'removing': data.get('diag_removing_env_line'),
                  'masked': data.get('diag_env_arg_masked'),
                  'lines': data.get('diag_first_lines', [])[:4]}),
                ('no_jit_token_or_marker_in_logs',
                 not data.get('raw_token_in_diag') and
                 not data.get('marker_in_diag'),
                 'no raw JIT token or synthetic credential marker in runner diagnostic log',
                 {'raw_in_diag': data.get('raw_token_in_diag'),
                  'marker_in_diag': data.get('marker_in_diag')}),
                ('jit_not_on_tmpfs_or_readonly_rootfs',
                 data.get('runner_dir_tmpfs') is False and
                 data.get('rootfs_write_denied') is False and
                 bool(data.get('runner_files_present')),
                 'GAP: valid JIT run requires writable rootfs; runner state/.credentials persist in container layer (not tmpfs) until container removal; not read-only-rootfs-tmpfs feasible',
                 {'runner_dir_tmpfs': data.get('runner_dir_tmpfs'),
                  'rootfs_write_denied': data.get('rootfs_write_denied'),
                  'files': data.get('runner_files_present'),
                  'host_readonly': data['host']['readonly_rootfs'],
                  'tmpfs': data['host']['declared_tmpfs']}),
                ('credentials_transient_marker_in_container_only',
                 data.get('credentials_has_marker') is True and
                 len(data.get('envs_with_marker', [])) == 0,
                 '.credentials holds synthetic marker transiently in writable container layer; no process env contains marker',
                 {'credentials_has_marker': data.get('credentials_has_marker'),
                  'envs_with_marker': data.get('envs_with_marker')}),
            ]
            for check_id, ok, detail, observed in checks:
                self.add(check_id, 'runtime_lifecycle',
                         'PASS' if ok else 'FAIL', detail, observed=observed)
            # Confirm the listener retries connection and does not exit by itself.
            linger_seconds = 8.0
            deadline = time.monotonic() + linger_seconds
            still_running = True
            while time.monotonic() < deadline:
                st = self.docker(['inspect', name], timeout=15)
                if st.returncode != 0:
                    still_running = False
                    break
                try:
                    state = json.loads(st.stdout.decode())[0]['State']
                    if not state.get('Running'):
                        still_running = False
                        break
                except (ValueError, KeyError, IndexError):
                    pass
                time.sleep(0.5)
            self.add('listener_linger_without_timeout_gap',
                     'single_job_exit',
                     'PASS' if still_running else 'FAIL',
                     'GAP: existing entrypoint/run.sh has no timeout; unreachable-server synthetic Runner.Listener remains alive retrying beyond 8s (outer pool TTL/cleanup required)',
                     observed={'still_running_after_s': linger_seconds})
            stop_started = time.monotonic()
            self.docker(['stop', '-t', '10', name], timeout=25)
            try:
                out_b, err_b = client.communicate(timeout=20)
            except subprocess.TimeoutExpired:
                client.kill()
                out_b, err_b = client.communicate()
            stop_elapsed = round(time.monotonic() - stop_started, 2)
            out = out_b.decode('utf-8', 'replace')
            err = err_b.decode('utf-8', 'replace')
            leaked = self.marker in out + err or good in out + err
            self.logs['writable-running-output.log'] = self.sanitize(
                f'client_exit={client.returncode} stop_elapsed_s={stop_elapsed}\n'
                f'stdout:\n{out}\nstderr:\n{err}', good,
            )
            self.add('writable_lifecycle_no_secret_output',
                     'runtime_lifecycle',
                     'PASS' if not leaked else 'FAIL',
                     'container stdout/stderr contain no JIT token or marker; stop completed',
                     observed={'client_exit': client.returncode,
                               'stop_elapsed_s': stop_elapsed,
                               'leaked': bool(leaked),
                               'stderr': self.sanitize(err[:300], good)})
        finally:
            self.docker(['rm', '-f', name], timeout=30)
            try:
                client.kill()
            except OSError:
                pass

    def check_proxy_egress(self) -> None:
        self.proxy_section = {
            'owner': 'ctx_d30d2353ae0e',
            'proxy_image': self.proxy_image,
            'proxy_digest': self.proxy_digest,
            'expected_proxy_digest': EXPECTED_PROXY_DIGEST,
            'owner_worktree_reference':
                'H:/DEV/MJobs-worktrees/dsh-proxy-image-qual',
            'owner_evidence_report':
                'H:/DEV/MJobs-worktrees/dsh-proxy-image-qual/docs/evidence/'
                '2026-12-21-mjobs-main-integration-proxy-image/'
                'QUALIFICATION_REPORT.md',
            'status': 'NOT_MEASURED',
        }
        inner_net = 'mjobs-jitverify-inner-' + uuid.uuid4().hex[:8]
        outer_net = 'mjobs-jitverify-outer-' + uuid.uuid4().hex[:8]
        proxy_name = 'mjobs-jitverify-proxy-' + uuid.uuid4().hex[:8]
        inner_cidr = '10.254.90.0/28'
        outer_net_obj = ipaddress.ip_network(inner_cidr)
        outer_cidr = str(ipaddress.ip_network((
            int(outer_net_obj.network_address) + outer_net_obj.num_addresses,
            outer_net_obj.prefixlen,
        )))
        try:
            create_inner = self.docker([
                'network', 'create', '--internal', '--driver', 'bridge',
                '--subnet', inner_cidr, '--label', LABEL, inner_net,
            ], timeout=30)
            create_outer = self.docker([
                'network', 'create', '--driver', 'bridge',
                '--subnet', outer_cidr, '--label', LABEL, outer_net,
            ], timeout=30)
            if create_inner.returncode != 0 or create_outer.returncode != 0:
                self.add('proxy_egress_isolated_network',
                         'egress_proxy', 'NOT_MEASURED',
                         'could not create isolated networks: '
                         + self.sanitize(
                             create_inner.stderr.decode('utf-8', 'replace') +
                             create_outer.stderr.decode('utf-8', 'replace'))[:300])
                return
            self.cleanup_items.extend([inner_net, outer_net, proxy_name])
            proxy_proc = self.docker([
                'run', '-d', '--name', proxy_name, '--pull=never',
                '--label', LABEL, '--restart', 'no',
                '--read-only', '--cap-drop', 'ALL',
                '--security-opt', 'no-new-privileges:true',
                '--user', '1002:1002', '--cpus', '0.5',
                '--memory', '256m', '--memory-swap', '256m',
                '--pids-limit', '256',
                '--tmpfs', '/tmp:rw,noexec,nosuid,size=16m',
                '--tmpfs', '/var/log/squid:rw,noexec,nosuid,size=16m',
                '--tmpfs', '/var/spool/squid:rw,noexec,nosuid,size=16m',
                '--tmpfs', '/run:rw,noexec,nosuid,size=8m',
                '--network', inner_net,
                '--network-alias', 'mjobs-main-integration-egress-proxy',
                self.proxy_image,
            ], timeout=60)
            if proxy_proc.returncode != 0:
                self.add('proxy_egress_isolated_network',
                         'egress_proxy', 'NOT_MEASURED',
                         'qualified proxy did not start: '
                         + self.sanitize(proxy_proc.stderr.decode(
                             'utf-8', 'replace'))[:300])
                return
            connect = self.docker(
                ['network', 'connect', outer_net, proxy_name], timeout=30
            )
            if connect.returncode != 0:
                self.add('proxy_egress_isolated_network',
                         'egress_proxy', 'NOT_MEASURED',
                         'could not attach proxy to egress bridge')
                return
            time.sleep(1.0)
            proxy_info = json.loads(self.docker(
                ['inspect', proxy_name], timeout=30
            ).stdout.decode('utf-8'))[0]
            proxy_id = proxy_info.get('Image')
            self.proxy_section['proxy_container_image_id'] = proxy_id
            probe_code = '\n'.join([
                'import json, socket, urllib.request, urllib.error',
                'res = {}',
                'def conn(host, port, timeout=3):',
                '  try:',
                '    with socket.create_connection((host, port), timeout=timeout): return "CONNECTED"',
                '  except Exception as exc: return type(exc).__name__ + ": " + str(exc)[:120]',
                'res["direct_public_1_1_1_1_443"] = conn("1.1.1.1", 443)',
                'res["direct_gateway_10_254_90_1_80"] = conn("10.254.90.1", 80)',
                'res["direct_proxy_3128"] = conn("mjobs-main-integration-egress-proxy", 3128)',
                'def fetch(url):',
                '  try:',
                '    with urllib.request.urlopen(url, timeout=15) as r: return {"status": r.status, "body": r.read(80).decode("utf-8", "replace")}',
                '  except urllib.error.HTTPError as exc: return {"status": exc.code}',
                '  except Exception as exc: return {"error": type(exc).__name__ + ": " + str(exc)[:160]}',
                'res["allowed_api_github_zen"] = fetch("https://api.github.com/zen")',
                'res["denied_example_com"] = fetch("https://example.com/")',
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
            probe = self.run_container(
                ['-I', '-c', probe_code], read_only=True,
                network=inner_net, entrypoint='/usr/bin/python3.12',
                env=proxy_env, timeout=60,
            )
            data = {}
            for line in probe.stdout.decode('utf-8', 'replace').splitlines():
                if line.startswith('__JSON__'):
                    data = json.loads(line[len('__JSON__'):])
            allowed = data.get('allowed_api_github_zen', {})
            denied = data.get('denied_example_com', {})
            ok = (
                probe.returncode == 0 and
                proxy_id == EXPECTED_PROXY_DIGEST and
                data.get('direct_public_1_1_1_1_443') != 'CONNECTED' and
                data.get('direct_gateway_10_254_90_1_80') != 'CONNECTED' and
                data.get('direct_proxy_3128') == 'CONNECTED' and
                allowed.get('status') == 200 and
                denied.get('status') != 200
            )
            self.proxy_section.update({
                'status': 'PASS' if ok else 'FAIL',
                'proxy_container_image_id': proxy_id,
                'inner_network_cidr': inner_cidr,
                'egress_network_cidr': outer_cidr,
                'probe': data,
                'note': 'proxy qualification owned by ctx_d30d2353ae0e; '
                        'this check verifies existing image container egress '
                        'is denied directly and allowed only via the qualified proxy',
            })
            self.logs['proxy-egress.json'] = json.dumps(
                self.proxy_section, indent=2
            )
            self.add('existing_image_egress_via_qualified_proxy',
                     'egress_proxy', 'PASS' if ok else 'FAIL',
                     'existing image on internal 10.254.90.0/28 has no direct public/gateway egress; allowlisted HTTPS works only through ctx_d30d2353ae0e proxy digest',
                     observed=data)
            # Verify proxy env reaches a synthetic Runner.Listener from the
            # existing image (writable rootfs required for runner start).
            name = 'mjobs-jitverify-env-' + uuid.uuid4().hex[:8]
            cmd = [
                'run', '--rm', '--pull=never', '--name', name,
                '--label', LABEL, '-i', '--cap-drop', 'ALL',
                '--security-opt', 'no-new-privileges:true',
                '--pids-limit', '512', '--cpus', '1', '--memory', '2g',
                '--memory-swap', '2g', '--user', '1001:1001',
                '--network', inner_net, '--entrypoint', JIT_ENTRYPOINT,
            ]
            for key, value in proxy_env.items():
                cmd.extend(['-e', f'{key}={value}'])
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
                for _ in range(80):
                    st = self.docker(['inspect', name], timeout=15)
                    if st.returncode == 0:
                        try:
                            if json.loads(st.stdout.decode())[0]['State']['Running']:
                                break
                        except (ValueError, KeyError, IndexError):
                            pass
                    time.sleep(0.25)
                time.sleep(1.5)
                script = '\n'.join([
                    'import json, pathlib',
                    'out = {}',
                    'for d in pathlib.Path("/proc").iterdir():',
                    '  if not d.name.isdigit(): continue',
                    '  try:',
                    '    c = (d / "cmdline").read_bytes().replace(b"\\x00", b" ").decode("utf-8", "replace")',
                    '    if "Runner.Listener run" not in c: continue',
                    '    env = pathlib.Path(f"/proc/{d.name}/environ").read_bytes().decode("utf-8", "replace").split("\\x00")',
                    '    out["listener_env_keys"] = sorted(x.split("=", 1)[0] for x in env if x)',
                    '    out["proxy_entries"] = sorted(x for x in env if x.split("=", 1)[0] in ["HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "NO_PROXY", "no_proxy"])',
                    '  except OSError: pass',
                    'print("__JSON__" + json.dumps(out))',
                ])
                ep = self.docker([
                    'exec', '--user', '1001:1001', name,
                    '/usr/bin/python3.12', '-I', '-c', script,
                ], timeout=30)
                env_data = {}
                for line in ep.stdout.decode('utf-8', 'replace').splitlines():
                    if line.startswith('__JSON__'):
                        env_data = json.loads(line[len('__JSON__'):])
                expected = {f'{k}={v}' for k, v in proxy_env.items()}
                env_ok = (
                    ep.returncode == 0 and
                    set(env_data.get('proxy_entries', [])) == expected
                )
                self.proxy_section['runner_env_inheritance'] = {
                    'ok': env_ok,
                    'proxy_entries': env_data.get('proxy_entries'),
                }
                self.add('existing_jit_listener_proxy_env',
                         'egress_proxy', 'PASS' if env_ok else 'FAIL',
                         'launcher proxy env reaches standard Runner.Listener process',
                         expected=sorted(expected),
                         observed=env_data.get('proxy_entries'))
            finally:
                self.docker(['stop', '-t', '10', name], timeout=25)
                self.docker(['rm', '-f', name], timeout=30)
                try:
                    client.kill()
                except OSError:
                    pass
        finally:
            self.docker(['rm', '-f', proxy_name], timeout=30)
            self.docker(['network', 'rm', outer_net], timeout=30)
            self.docker(['network', 'rm', inner_net], timeout=30)

    def finish(self) -> int:
        cleanup_at = utc_now()
        cleanup_containers = self.docker(
            ['ps', '-aq', '--filter', f'label={LABEL}'], timeout=30
        ).stdout.decode().split()
        cleanup_networks = self.docker(
            ['network', 'ls', '-q', '--filter', f'label={LABEL}'], timeout=30
        ).stdout.decode().split()
        cleanup_ok = not cleanup_containers and not cleanup_networks
        self.add(
            'cleanup_zero_leftovers', 'cleanup',
            'PASS' if cleanup_ok else 'FAIL',
            'verification left zero labeled containers and networks',
            observed={'leftover_containers': cleanup_containers,
                      'leftover_networks': cleanup_networks},
        )
        self.logs['cleanup.log'] = (
            f'cleanup_at={cleanup_at}\n'
            f'leftover_containers={cleanup_containers}\n'
            f'leftover_networks={cleanup_networks}\n'
        )
        failed = [c for c in self.checks if c['status'] == 'FAIL']
        not_measured = [c for c in self.checks if c['status'] == 'NOT_MEASURED']
        report = {
            'schema_version': 1,
            'task': 'Orca item 68: read-only verification of existing workload image mjobs-main-integration:e39331a stdin-only JIT entrypoint contract (existing image rejected for B1 read-only runtime; dedicated JIT runner image is B1 dependency)',
            'generated_at': utc_now(),
            'metadata': self.metadata,
            'cleanup': {
                'checked_at': cleanup_at,
                'leftover_containers': cleanup_containers,
                'leftover_networks': cleanup_networks,
                'zero_leftovers': cleanup_ok,
            },
            'summary': {
                'total': len(self.checks),
                'passed': sum(1 for c in self.checks if c['status'] == 'PASS'),
                'failed': len(failed),
                'not_measured': len(not_measured),
                'verdict': 'VERIFIED_WITH_GAPS' if not failed else 'FAIL',
                'live_jit_registration_and_job_execution': 'NOT_MEASURED',
            },
            'proxy_coordination': self.proxy_section,
            'checks': self.checks,
        }
        text = self.sanitize(
            json.dumps(report, indent=2), getattr(self, 'good_token', '')
        )
        (self.evidence_dir / 'verification.json').write_text(
            text + '\n', encoding='utf-8', newline='\n'
        )
        for name, content in self.logs.items():
            (self.logs_dir / name).write_text(
                self.sanitize(content), encoding='utf-8', newline='\n'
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
    parser.add_argument('--image', default=DEFAULT_IMAGE)
    parser.add_argument('--proxy-image', default=PROXY_REF)
    parser.add_argument('--evidence-dir', type=Path,
                        default=DEFAULT_EVIDENCE_DIR)
    args = parser.parse_args()
    evidence_dir = args.evidence_dir.resolve()
    evidence_dir.mkdir(parents=True, exist_ok=True)
    verifier = Verifier(args.image, evidence_dir, args.proxy_image)
    try:
        verifier.inspect_metadata()
        verifier.check_stdin_contract()
        verifier.check_normalize_behavior()
        verifier.check_readonly_and_tmpfs()
        verifier.check_runtime_lifecycle()
        verifier.check_proxy_egress()
    finally:
        for item in verifier.cleanup_items:
            verifier.docker(['rm', '-f', item], timeout=30)
            verifier.docker(['network', 'rm', item], timeout=30)
    return verifier.finish()


if __name__ == '__main__':
    raise SystemExit(main())
