"""Hermetic tests for the Stage 1 local CPU runner infrastructure."""
from __future__ import annotations

import base64
import contextlib
import dataclasses
import hashlib
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[2]
FAKE_PAT = 'unit-test-pat-not-a-real-credential'
FAKE_JIT = 'UNIT_TEST_SINGLE_USE_JIT_VALUE'


def load_module(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


supervisor_mod = load_module('mjobs_runner_supervisor', 'infra/local-runner/scripts/runner_supervisor.py')
drift_mod = load_module('mjobs_dependency_drift', 'infra/local-runner/scripts/check_dependency_drift.py')
staleness_mod = load_module('mjobs_image_staleness', 'infra/local-runner/scripts/check_image_staleness.py')
normalize_mod = load_module('mjobs_normalize_jit', 'infra/local-runner/image/normalize_jit.py')
allowlist_mod = load_module('mjobs_proxy_allowlist', 'infra/local-runner/proxy/allowlist.py')
build_mod = load_module('mjobs_build_runner_image', 'infra/local-runner/scripts/build_runner_image.py')
egress_mod = load_module('mjobs_egress_negative', 'infra/local-runner/scripts/test_egress_negative.py')


class FakeProcess:
    def __init__(self, poll_result=None):
        self.poll_result = poll_result
        self.killed = False

    def poll(self):
        return self.poll_result

    def kill(self):
        self.killed = True


class FakeAPI:
    def __init__(self, runners=None, jit_config=FAKE_JIT):
        self.runners = list(runners or [])
        self.jit_config = jit_config
        self.generated = []
        self.deleted = []
        self.list_calls = 0
        self.next_id = 100

    def generate_jitconfig(self, name):
        self.generated.append(name)
        self.next_id += 1
        return supervisor_mod.JitRunner(
            runner_id=self.next_id,
            name=name,
            encoded_jit_config=self.jit_config,
        )

    def list_runners(self):
        self.list_calls += 1
        return list(self.runners)

    def delete_runner(self, runner_id):
        self.deleted.append(runner_id)
        return True


class FakeRuntime:
    def __init__(self):
        self.preflight_calls = []
        self.created_volumes = []
        self.started = []
        self.stopped = []
        self.killed = []
        self.removed_volumes = []
        self.workspace_used = None
        self.vm_free = 50 * 1024**3
        self.prelaunch_free = 50 * 1024**3
        self.host_free = 200 * 1024**3
        self.processes = []
        self.poll_result = None

    def preflight(self, image, internal_network, proxy_container):
        self.preflight_calls.append((image, internal_network, proxy_container))

    def create_volume(self, name, *, slot, nonce):
        self.created_volumes.append((name, slot, nonce))

    def start_container(self, args, jit_config):
        process = FakeProcess(self.poll_result)
        self.started.append((list(args), jit_config, process))
        self.processes.append(process)
        return process

    def measure_workspace_bytes(self, container_name):
        return self.workspace_used

    def measure_vm_free_bytes(self, container_name):
        return self.vm_free

    def measure_vm_free_bytes_prelaunch(self, image):
        return self.prelaunch_free

    def host_free_bytes(self, path='H:/'):
        return self.host_free

    def stop_container(self, container_name, timeout=30):
        self.stopped.append(container_name)

    def kill_container(self, container_name):
        self.killed.append(container_name)

    def remove_volume(self, volume_name):
        self.removed_volumes.append(volume_name)


def make_config(**kwargs):
    return supervisor_mod.load_config(
        ROOT / 'infra/local-runner/config/runner.json',
        environ={},
        **kwargs,
    )


class ConfigAndContainerArgTests(unittest.TestCase):
    def test_stage1_single_default_and_dual_scale_profile(self):
        single = make_config()
        self.assertEqual(single.profile.name, 'stage1_single')
        self.assertEqual((single.profile.slots, single.profile.cpus), (1, 2))
        self.assertEqual(single.watchdog.poll_interval_seconds, 15)
        self.assertGreaterEqual(single.watchdog.workspace_hard_limit_bytes, 8 * 1024**3)
        self.assertLessEqual(single.watchdog.workspace_hard_limit_bytes, 10 * 1024**3)

        dual = supervisor_mod.load_config(
            ROOT / 'infra/local-runner/config/runner.json',
            environ={'MJOBS_RUNNER_SLOTS': '2'},
        )
        self.assertEqual(dual.profile.name, 'stage1_dual')
        self.assertEqual((dual.profile.slots, dual.profile.cpus), (2, 3))
        self.assertEqual(dual.profile.memory, '4g')
        self.assertEqual(dual.profile.memory_swap, '4g')
        self.assertEqual(dual.profile.pids_limit, 2048)
        self.assertEqual(dual.profile.shm_size, '512m')

        with self.assertRaises(supervisor_mod.ConfigError):
            supervisor_mod.load_config(
                ROOT / 'infra/local-runner/config/runner.json',
                environ={'MJOBS_RUNNER_SLOTS': '3'},
            )
        with self.assertRaises(supervisor_mod.ConfigError):
            supervisor_mod.load_config(
                ROOT / 'infra/local-runner/config/runner.json',
                profile='stage1_dual',
                slots=1,
            )

    def test_tampered_resource_config_fails_closed(self):
        raw = json.loads((ROOT / 'infra/local-runner/config/runner.json').read_text(encoding='utf-8'))
        raw['profiles']['stage1_single']['cpus'] = 8
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'runner.json'
            path.write_text(json.dumps(raw), encoding='utf-8')
            with self.assertRaises(supervisor_mod.ConfigError):
                supervisor_mod.load_config(path, environ={})

    def test_container_args_are_hardened_and_secret_free(self):
        config = make_config()
        args = supervisor_mod.build_container_args(
            config,
            name='mjobs-local-1-abc123',
            volume='mjobs-ws-1-abc123',
            slot=1,
            nonce='abc123',
        )
        joined = ' '.join(args)
        self.assertEqual(args[0], 'run')
        for flag in ('-i', '--rm', '--init', '--pull=never', '--read-only',
                     '--cap-drop=ALL', 'no-new-privileges:true', '--user=1001:1001',
                     '--cpus=2', '--memory=4g', '--memory-swap=4g',
                     '--pids-limit=2048', '--shm-size=512m',
                     '--log-driver local', '--log-opt max-size=10m',
                     '--log-opt max-file=3', '--network mjobs-runners-internal'):
            self.assertIn(flag, joined)
        self.assertIn('nofile=4096:4096', joined)
        self.assertIn('core=0', joined)
        self.assertIn('--tmpfs /tmp:rw,noexec,nosuid,size=512m', joined)
        self.assertIn('--mount type=volume,source=mjobs-ws-1-abc123,destination=/var/lib/mjobs-runner', joined)
        self.assertIn('HTTPS_PROXY=http://mjobs-egress-proxy:3128', joined)
        self.assertIn('NO_PROXY=localhost,127.0.0.1,::1', joined)
        self.assertNotIn('--privileged', joined)
        self.assertNotIn('--cap-add', joined)
        self.assertNotIn('--network host', joined)
        self.assertNotIn('docker.sock', joined)
        self.assertNotIn('type=bind', joined)
        self.assertNotIn('H:', joined)
        self.assertNotIn('C:', joined)
        self.assertNotIn('-d', args[1:])
        self.assertEqual(args[-1], config.image)
        self.assertEqual(sum(1 for i, item in enumerate(args) if item == '--mount'), 1)
        self.assertEqual(args.count('--mount'), 1)

    def test_dual_profile_args_use_cpus_three(self):
        config = make_config(slots=2)
        args = supervisor_mod.build_container_args(
            config,
            name='mjobs-local-2-def456',
            volume='mjobs-ws-2-def456',
            slot=2,
            nonce='def456',
        )
        self.assertIn('--cpus=3', args)
        self.assertIn('--memory=4g', args)
        self.assertIn('--memory-swap=4g', args)
        self.assertIn('--pids-limit=2048', args)
        self.assertIn('--shm-size=512m', args)

    def test_bad_names_are_rejected(self):
        config = make_config()
        with self.assertRaises(supervisor_mod.ConfigError):
            supervisor_mod.build_container_args(
                config, name='not-local', volume='mjobs-ws-1-a', slot=1, nonce='a'
            )
        with self.assertRaises(supervisor_mod.ConfigError):
            supervisor_mod.build_container_args(
                config, name='mjobs-local-1-a', volume='not-a-volume', slot=1, nonce='a'
            )


class ComposeImageProxyTests(unittest.TestCase):
    def test_compose_and_scale_override(self):
        compose = yaml.safe_load((ROOT / 'infra/local-runner/compose.yaml').read_text(encoding='utf-8'))
        self.assertTrue(compose['networks']['mjobs-runners-internal']['internal'])
        self.assertFalse(bool(compose['networks']['mjobs-runners-egress'].get('internal', False)))
        self.assertEqual(
            compose['networks']['mjobs-runners-internal']['ipam']['config'][0]['subnet'],
            '172.30.240.0/24',
        )
        proxy = compose['services']['egress-proxy']
        self.assertEqual(set(proxy['networks']), {'mjobs-runners-internal', 'mjobs-runners-egress'})
        self.assertTrue(proxy['read_only'])
        self.assertEqual(proxy['cap_drop'], ['ALL'])
        self.assertIn('no-new-privileges:true', proxy['security_opt'])
        self.assertNotIn('ports', proxy)
        runner = compose['services']['runner']
        self.assertEqual(runner['profiles'], ['manual-runner'])
        self.assertTrue(runner['read_only'])
        self.assertTrue(runner['init'])
        self.assertTrue(runner['stdin_open'])
        self.assertEqual(runner['cap_drop'], ['ALL'])
        self.assertEqual(runner['pids_limit'], 2048)
        self.assertEqual(str(runner['shm_size']), '512m')
        self.assertEqual(str(runner['mem_limit']), '4g')
        self.assertEqual(str(runner['memswap_limit']), '4g')
        self.assertEqual(runner['cpus'], 2)
        self.assertEqual(runner['networks'], ['mjobs-runners-internal'])
        self.assertNotIn('ports', runner)
        self.assertNotIn('privileged', runner)
        mount = runner['volumes'][0]
        self.assertEqual(mount['type'], 'volume')
        self.assertEqual(mount['target'], '/var/lib/mjobs-runner')
        self.assertEqual(mount['source'], 'mjobs-runner-manual-workspace')
        self.assertEqual(
            runner['environment']['HTTPS_PROXY'],
            'http://mjobs-egress-proxy:3128',
        )
        override = yaml.safe_load((ROOT / 'infra/local-runner/compose.scale2.yaml').read_text(encoding='utf-8'))
        self.assertEqual(override['services']['runner']['cpus'], 3)
        self.assertEqual(override['services']['runner']['deploy']['replicas'], 2)

    def test_dockerfiles_version_pins_and_entrypoint_hygiene(self):
        versions = json.loads((ROOT / 'infra/local-runner/versions.lock').read_text(encoding='utf-8'))
        image_dockerfile = (ROOT / 'infra/local-runner/image/Dockerfile').read_text(encoding='utf-8')
        proxy_dockerfile = (ROOT / 'infra/local-runner/proxy/Dockerfile').read_text(encoding='utf-8')
        self.assertIn(versions['image']['base_digest'], image_dockerfile)
        self.assertIn(versions['image']['base_digest'], proxy_dockerfile)
        self.assertIn(versions['node']['linux_x64_sha256'], image_dockerfile)
        self.assertIn(versions['node']['shasums_asc_sha256'], image_dockerfile)
        self.assertIn(versions['node']['keyring_kbx_sha256'], image_dockerfile)
        self.assertIn(versions['actions_runner']['linux_x64_sha256'], image_dockerfile)
        self.assertIn('gpgv', image_dockerfile)
        self.assertIn('--require-hashes', image_dockerfile)
        self.assertIn('USER 1001:1001', image_dockerfile)
        self.assertIn('apt-manifest.txt', image_dockerfile)
        self.assertIn('manifest.txt', image_dockerfile)
        self.assertIn('PYTHONDONTWRITEBYTECODE=1', image_dockerfile)
        self.assertNotIn('docker.sock', image_dockerfile)
        self.assertNotIn('--privileged', image_dockerfile)
        self.assertIn('disableUpdate', (ROOT / 'infra/local-runner/image/normalize_jit.py').read_text(encoding='utf-8'))
        entrypoint = (ROOT / 'infra/local-runner/image/entrypoint.sh').read_text(encoding='utf-8')
        self.assertNotIn('set -x', entrypoint)
        self.assertIn('ACTIONS_RUNNER_INPUT_JITCONFIG', entrypoint)
        self.assertIn('exec ./run.sh', entrypoint)
        self.assertNotIn('--jitconfig', entrypoint)

    def test_keyring_and_lock_hashes_match_manifest(self):
        versions = json.loads((ROOT / 'infra/local-runner/versions.lock').read_text(encoding='utf-8'))
        keyring_b64 = (ROOT / 'infra/local-runner/keys/node-release-keyring.kbx.b64').read_bytes()
        keyring = base64.b64decode(keyring_b64)
        self.assertEqual(
            hashlib.sha256(keyring).hexdigest(),
            versions['node']['keyring_kbx_sha256'],
        )
        self.assertIn(
            bytes.fromhex(versions['node']['node_release_signer_public_id']),
            keyring,
        )
        self.assertNotIn('signing_key_fingerprint', versions['node'])
        lock_text = (ROOT / 'infra/local-runner/image/requirements.lock.txt').read_text(encoding='utf-8')
        self.assertEqual(
            hashlib.sha256(lock_text.encode('utf-8')).hexdigest(),
            versions['python']['requirements_lock_sha256'],
        )
        self.assertIn('--require-hashes', lock_text)
        self.assertIn('--hash=sha256:', lock_text)
        for package in ('PyYAML==6.0.3', 'Markdown==3.9', 'pytest==9.0.3', 'playwright==1.63.0'):
            self.assertIn(package, lock_text)

    def test_proxy_allowlist_and_squid_config_agree(self):
        config = (ROOT / 'infra/local-runner/proxy/squid.conf').read_text(encoding='utf-8')
        allowed_tokens = set()
        for line in config.splitlines():
            fields = line.strip().split()
            if len(fields) >= 4 and fields[:3] == ['acl', 'allowed_domains', 'dstdomain']:
                allowed_tokens.update(fields[3:])
        for domain in allowlist_mod.ALLOWED_DOMAINS:
            self.assertTrue(
                any(
                    token == domain
                    or (token.startswith('.') and (domain == token[1:] or domain.endswith(token)))
                    for token in allowed_tokens
                ),
                f'{domain} is not covered by squid.conf dstdomain tokens {sorted(allowed_tokens)}',
            )
        for network in allowlist_mod.DENIED_NETWORKS:
            self.assertIn(str(network), config)
        self.assertIn('http_access deny private_dst', config)
        self.assertIn('http_access deny to_localhost', config)
        self.assertIn('http_access deny CONNECT !SSL_ports', config)
        self.assertIn('http_access allow CONNECT allowed_domains SSL_ports', config)
        self.assertIn('http_access deny all', config)
        self.assertNotIn('\nhttp_access allow all\n', '\n' + config + '\n')
        self.assertIn('acl runner_net src 172.30.240.0/24', config)
        self.assertTrue(allowlist_mod.is_allowed_domain('api.github.com'))
        self.assertTrue(allowlist_mod.is_allowed_domain('objects.githubusercontent.com'))
        self.assertTrue(allowlist_mod.is_allowed_domain('registry.npmjs.org'))
        self.assertFalse(allowlist_mod.is_allowed_domain('evilgithub.com'))
        self.assertFalse(allowlist_mod.is_allowed_domain('github.com.evil.example'))
        self.assertFalse(allowlist_mod.is_allowed_domain('raw.githubusercontent.com.evil'))
        self.assertTrue(allowlist_mod.is_denied_ip('10.0.0.1'))
        self.assertTrue(allowlist_mod.is_denied_ip('172.17.0.1'))
        self.assertTrue(allowlist_mod.is_denied_ip('192.168.65.254'))
        self.assertTrue(allowlist_mod.is_denied_ip('169.254.169.254'))
        self.assertTrue(allowlist_mod.is_denied_ip('127.0.0.1'))
        self.assertTrue(allowlist_mod.is_denied_ip('::1'))
        self.assertTrue(allowlist_mod.is_denied_ip('fe80::1'))
        self.assertFalse(allowlist_mod.is_denied_ip('140.82.112.3'))

    def test_normalize_jit_sets_disable_update_and_ephemeral(self):
        inner = base64.b64encode(json.dumps({
            'agentName': 'mjobs-local-1-a',
            'disableUpdate': False,
            'ephemeral': False,
            'workFolder': '_work',
        }).encode()).decode()
        outer = base64.b64encode(json.dumps({
            '.runner': inner,
            '.credentials': base64.b64encode(b'{}').decode(),
        }).encode()).decode()
        normalized = normalize_mod.normalize_jit_config(outer)
        decoded_outer = json.loads(base64.b64decode(normalized))
        runner = json.loads(base64.b64decode(decoded_outer['.runner']))
        self.assertTrue(runner['disableUpdate'])
        self.assertTrue(runner['ephemeral'])
        self.assertEqual(runner['agentName'], 'mjobs-local-1-a')
        self.assertEqual(runner['workFolder'], '_work')
        self.assertIn('.credentials', decoded_outer)
        with self.assertRaises(Exception):
            normalize_mod.normalize_jit_config('not-base64-secret-value')


class SupervisorTests(unittest.TestCase):
    def test_jit_flow_keeps_pat_and_jit_out_of_argv_env_and_logs(self):
        api = FakeAPI()
        runtime = FakeRuntime()
        stream = io.StringIO()
        supervisor = supervisor_mod.Supervisor(
            make_config(),
            FAKE_PAT,
            api=api,
            runtime=runtime,
            log_stream=stream,
            clock=lambda: 1000.0,
            sleep=lambda _seconds: None,
            nonce_factory=lambda: 'abc123def456',
        )
        self.assertEqual(supervisor.run(max_cycles=1), 0)
        self.assertEqual(api.generated, ['mjobs-local-1-abc123def456'])
        self.assertEqual(api.deleted, [101])
        self.assertEqual(runtime.created_volumes, [('mjobs-ws-1-abc123def456', 1, 'abc123def456')])
        self.assertEqual(runtime.stopped, ['mjobs-local-1-abc123def456'])
        self.assertEqual(runtime.removed_volumes, ['mjobs-ws-1-abc123def456'])
        args, stdin_jit, process = runtime.started[0]
        self.assertEqual(stdin_jit, FAKE_JIT)
        self.assertNotIn(FAKE_JIT, ' '.join(args))
        self.assertNotIn(FAKE_PAT, ' '.join(args))
        self.assertNotIn(FAKE_JIT, json.dumps(args))
        self.assertNotIn(FAKE_PAT, json.dumps(args))
        logs = '\n'.join(supervisor.logger.records) + '\n' + stream.getvalue()
        self.assertNotIn(FAKE_PAT, logs)
        self.assertNotIn(FAKE_JIT, logs)
        self.assertIn('launched name=mjobs-local-1-abc123def456', logs)

    def test_jit_api_error_does_not_leak_token(self):
        secret = 'github_' + 'pat_' + 'x' * 30
        captured = {}

        def transport(method, url, headers, data, timeout):
            captured.update(method=method, url=url, headers=headers, data=data)
            if method == 'POST':
                return 201, json.dumps({
                    'runner': {'id': 7, 'name': 'mjobs-local-1-a'},
                    'encoded_jit_config': FAKE_JIT,
                }).encode()
            raise supervisor_mod.ApiError(403, 'HTTP 403')

        client = supervisor_mod.GitHubClient('MulattoTech/MJobs', secret, transport=transport)
        result = client.generate_jitconfig('mjobs-local-1-a')
        self.assertEqual(result.runner_id, 7)
        self.assertEqual(result.encoded_jit_config, FAKE_JIT)
        self.assertEqual(captured['method'], 'POST')
        self.assertTrue(captured['url'].endswith('/repos/MulattoTech/MJobs/actions/runners/generate-jitconfig'))
        payload = json.loads(captured['data'])
        self.assertEqual(payload['name'], 'mjobs-local-1-a')
        self.assertEqual(payload['labels'], ['mjobs-local'])
        self.assertEqual(payload['runner_group_id'], 1)
        self.assertEqual(payload['work_folder'], '_work')
        self.assertEqual(captured['headers']['Authorization'], f'Bearer {secret}')

        def failing_transport(method, url, headers, data, timeout):
            raise RuntimeError(f'transport leaked {secret}')

        failing = supervisor_mod.GitHubClient('MulattoTech/MJobs', secret, transport=failing_transport)
        with self.assertRaises(supervisor_mod.ApiError) as raised:
            failing.generate_jitconfig('mjobs-local-1-b')
        self.assertNotIn(secret, str(raised.exception))
        self.assertNotIn('leaked', str(raised.exception))

        def unauthorized(method, url, headers, data, timeout):
            return 403, b'{"message":"forbidden"}'

        denied = supervisor_mod.GitHubClient('MulattoTech/MJobs', secret, transport=unauthorized)
        with self.assertRaises(supervisor_mod.ApiError) as raised:
            denied.list_runners()
        self.assertNotIn(secret, str(raised.exception))
        self.assertNotIn('forbidden', str(raised.exception))

    def test_delete_runner_tolerates_already_removed(self):
        def transport(method, url, headers, data, timeout):
            if method == 'DELETE':
                return 404, b'{}'
            return 200, b'{}'

        client = supervisor_mod.GitHubClient('MulattoTech/MJobs', FAKE_PAT, transport=transport)
        self.assertFalse(client.delete_runner(99))

    def test_offline_reconcile_only_deletes_offline_prefixed_non_active(self):
        api = FakeAPI(runners=[
            {'id': 1, 'name': 'mjobs-local-1-old', 'status': 'offline'},
            {'id': 2, 'name': 'mjobs-local-1-online', 'status': 'online'},
            {'id': 3, 'name': 'unrelated-runner', 'status': 'offline'},
            {'id': 4, 'name': 'mjobs-local-1-active', 'status': 'offline'},
            {'id': 5, 'name': 'other-mjobs-local-1-old', 'status': 'offline'},
        ])
        stream = io.StringIO()
        redactor = supervisor_mod.Redactor()
        logger = supervisor_mod.SafeLogger(redactor, stream=stream)
        deleted = supervisor_mod.reconcile_offline_runners(
            api,
            runner_prefix='mjobs-local-',
            active_names={'mjobs-local-1-active'},
            logger=logger,
        )
        self.assertEqual([item['id'] for item in deleted], [1])
        self.assertEqual(api.deleted, [1])
        self.assertNotIn('unrelated-runner', stream.getvalue())

    def test_prelaunch_vm_free_floor_refuses_launch(self):
        runtime = FakeRuntime()
        runtime.prelaunch_free = 100
        api = FakeAPI()
        stream = io.StringIO()
        supervisor = supervisor_mod.Supervisor(
            make_config(),
            FAKE_PAT,
            api=api,
            runtime=runtime,
            log_stream=stream,
            clock=lambda: 0.0,
            sleep=lambda _seconds: None,
        )
        self.assertFalse(supervisor.launch_slot(1))
        self.assertEqual(api.generated, [])
        self.assertEqual(runtime.started, [])
        self.assertIn('ALERT:', stream.getvalue())
        self.assertIn('refusing launch', stream.getvalue())

    def test_unknown_vm_or_host_free_space_refuses_launch(self):
        for field in ('prelaunch_free', 'host_free'):
            with self.subTest(field=field):
                runtime = FakeRuntime()
                setattr(runtime, field, None)
                api = FakeAPI()
                stream = io.StringIO()
                supervisor = supervisor_mod.Supervisor(
                    make_config(),
                    FAKE_PAT,
                    api=api,
                    runtime=runtime,
                    log_stream=stream,
                    clock=lambda: 0.0,
                    sleep=lambda _seconds: None,
                )
                self.assertFalse(supervisor.launch_slot(1))
                self.assertEqual(api.generated, [])
                self.assertEqual(runtime.started, [])
                self.assertIn('measurement unavailable', stream.getvalue())
                self.assertIn('ALERT:', stream.getvalue())

    def test_host_free_floor_is_checked_during_run(self):
        runtime = FakeRuntime()
        stream = io.StringIO()
        supervisor = supervisor_mod.Supervisor(
            make_config(),
            FAKE_PAT,
            api=FakeAPI(),
            runtime=runtime,
            log_stream=stream,
            clock=lambda: 100.0,
            sleep=lambda _seconds: None,
            nonce_factory=lambda: 'abc123',
        )
        self.assertTrue(supervisor.launch_slot(1))
        runtime.host_free = 100
        supervisor._reap_and_watch()
        self.assertIn('host free space low during run', stream.getvalue())
        self.assertIn('mjobs-local-1-abc123', supervisor.active)

    def test_reconcile_uses_jit_returned_runner_name(self):
        class RenamedAPI(FakeAPI):
            def generate_jitconfig(self, name):
                self.generated.append(name)
                self.next_id += 1
                return supervisor_mod.JitRunner(
                    runner_id=self.next_id,
                    name='mjobs-local-api-returned',
                    encoded_jit_config=self.jit_config,
                )

        config = make_config()
        config = dataclasses.replace(
            config,
            watchdog=dataclasses.replace(config.watchdog, api_reconcile_interval_seconds=0),
        )
        api = RenamedAPI(runners=[
            {'id': 101, 'name': 'mjobs-local-api-returned', 'status': 'offline'},
        ])
        supervisor = supervisor_mod.Supervisor(
            config,
            FAKE_PAT,
            api=api,
            runtime=FakeRuntime(),
            log_stream=io.StringIO(),
            clock=lambda: 100.0,
            sleep=lambda _seconds: None,
            nonce_factory=lambda: 'abc123',
        )
        self.assertTrue(supervisor.launch_slot(1))
        self.assertEqual(supervisor.active['mjobs-local-1-abc123'].runner_name, 'mjobs-local-api-returned')
        supervisor._maybe_reconcile()
        self.assertEqual(api.deleted, [])
        self.assertIn('mjobs-local-1-abc123', supervisor.active)

    def test_workspace_hard_limit_kills_and_removes(self):
        runtime = FakeRuntime()
        runtime.workspace_used = 9 * 1024**3
        api = FakeAPI()
        stream = io.StringIO()
        supervisor = supervisor_mod.Supervisor(
            make_config(),
            FAKE_PAT,
            api=api,
            runtime=runtime,
            log_stream=stream,
            clock=lambda: 100.0,
            sleep=lambda _seconds: None,
            nonce_factory=lambda: 'abc123',
        )
        self.assertTrue(supervisor.launch_slot(1))
        supervisor._reap_and_watch()
        self.assertEqual(runtime.killed, ['mjobs-local-1-abc123'])
        self.assertTrue(runtime.processes[0].killed)
        self.assertEqual(runtime.removed_volumes, ['mjobs-ws-1-abc123'])
        self.assertEqual(api.deleted, [101])
        self.assertEqual(supervisor.active, {})
        self.assertIn('workspace disk limit exceeded', stream.getvalue())

    def test_idle_ttl_recycles_online_idle_runner(self):
        config = make_config()
        config = dataclasses.replace(
            config,
            watchdog=dataclasses.replace(
                config.watchdog,
                api_reconcile_interval_seconds=0,
                idle_ttl_seconds=10,
            ),
        )
        runtime = FakeRuntime()
        api = FakeAPI(runners=[
            {'id': 101, 'name': 'mjobs-local-1-abc123', 'status': 'online', 'busy': False},
        ])
        now = [100.0]
        supervisor = supervisor_mod.Supervisor(
            config,
            FAKE_PAT,
            api=api,
            runtime=runtime,
            log_stream=io.StringIO(),
            clock=lambda: now[0],
            sleep=lambda _seconds: None,
            nonce_factory=lambda: 'abc123',
        )
        self.assertTrue(supervisor.launch_slot(1))
        supervisor._reap_and_watch()
        self.assertIn('mjobs-local-1-abc123', supervisor.active)
        now[0] = 111.0
        supervisor._reap_and_watch()
        self.assertEqual(supervisor.active, {})
        self.assertEqual(runtime.killed, ['mjobs-local-1-abc123'])
        self.assertEqual(api.deleted, [101])

    def test_watchdog_action_distinguishes_idle_busy_offline(self):
        watchdog = supervisor_mod.WatchdogConfig(
            poll_interval_seconds=15,
            workspace_hard_limit_bytes=8 * 1024**3,
            vm_free_floor_bytes=10 * 1024**3,
            host_free_floor_bytes=100 * 1024**3,
            idle_ttl_seconds=900,
            busy_max_seconds=1500,
            startup_timeout_seconds=180,
            api_reconcile_interval_seconds=30,
        )
        action = supervisor_mod.watchdog_action
        self.assertEqual(action(status='online', busy=False, age_seconds=100, idle_for=901, busy_for=None, watchdog=watchdog), 'idle-ttl')
        self.assertIsNone(action(status='online', busy=False, age_seconds=100, idle_for=899, busy_for=None, watchdog=watchdog))
        self.assertEqual(action(status='online', busy=True, age_seconds=100, idle_for=None, busy_for=1501, watchdog=watchdog), 'busy-timeout')
        self.assertIsNone(action(status='online', busy=True, age_seconds=100, idle_for=None, busy_for=10, watchdog=watchdog))
        self.assertEqual(action(status='offline', busy=False, age_seconds=181, idle_for=None, busy_for=None, watchdog=watchdog), 'startup-timeout')
        self.assertIsNone(action(status='offline', busy=False, age_seconds=10, idle_for=None, busy_for=None, watchdog=watchdog))

    def test_logger_and_redactor_scrub_secrets_and_patterns(self):
        stream = io.StringIO()
        redactor = supervisor_mod.Redactor()
        redactor.add(FAKE_PAT)
        logger = supervisor_mod.SafeLogger(redactor, stream=stream)
        token_like = 'ghp_' + 'z' * 30
        logger.alert(f'failed with {FAKE_PAT} and {token_like} and {FAKE_JIT}')
        text = stream.getvalue() + '\n'.join(logger.records)
        self.assertNotIn(FAKE_PAT, text)
        self.assertNotIn(token_like, text)
        self.assertIn('[REDACTED]', text)
        # JIT is only registered by Supervisor while a launch is active; normal
        # code never interpolates JIT into messages in the first place.

    def test_load_pat_sources_and_no_pat_cli_argument(self):
        self.assertEqual(
            supervisor_mod.load_pat('env', environ={'MJOBS_LOCAL_RUNNER_PAT': ' env-pat '}),
            'env-pat',
        )
        self.assertEqual(
            supervisor_mod.load_pat('stdin', stdin=io.StringIO(' stdin-pat \n'), environ={}),
            'stdin-pat',
        )
        with self.assertRaises(supervisor_mod.CredentialError):
            supervisor_mod.load_pat('env', environ={})
        parser = supervisor_mod.build_parser()
        options = {action.dest for action in parser._actions}
        self.assertNotIn('pat', options)
        self.assertIn('pat_source', options)

    def test_docker_runtime_measures_inside_vm_and_guards_names(self):
        calls = []

        class Runtime(supervisor_mod.DockerRuntime):
            def _run(self, args, *, timeout=30, check=False):
                calls.append(list(args))
                if args[:2] == ['exec', 'mjobs-local-1-abc'] and args[2:3] == ['du']:
                    out = '2\t/var/lib/mjobs-runner\n'
                elif args[:2] == ['exec', 'mjobs-local-1-abc'] and args[2:3] == ['df']:
                    out = 'Filesystem 1024-blocks Used Available Capacity Mounted on\noverlay 100000 10000 90000 10% /\n'
                elif args[:2] == ['run', '--rm']:
                    out = 'Filesystem 1024-blocks Used Available Capacity Mounted on\noverlay 100000 10000 90000 10% /\n'
                else:
                    out = 'true\n'
                return supervisor_mod.subprocess.CompletedProcess(
                    ['docker', *args], 0, stdout=out, stderr=''
                )

        runtime = Runtime()
        self.assertEqual(runtime.measure_workspace_bytes('mjobs-local-1-abc'), 2048)
        self.assertIn('du', calls[-1])
        self.assertIn('/var/lib/mjobs-runner', calls[-1])
        self.assertEqual(runtime.measure_vm_free_bytes('mjobs-local-1-abc'), 90000 * 1024)
        self.assertIn('df', calls[-1])
        self.assertEqual(runtime.measure_vm_free_bytes_prelaunch('mjobs-ci-runner:local'), 90000 * 1024)
        prelaunch = calls[-1]
        self.assertIn('--network', prelaunch)
        self.assertIn('none', prelaunch)
        self.assertIn('--entrypoint', prelaunch)
        self.assertIn('/bin/df', prelaunch)
        runtime.preflight('mjobs-ci-runner:local', 'mjobs-runners-internal', 'mjobs-egress-proxy')
        runtime.kill_container('mjobs-local-1-abc')
        self.assertEqual(calls[-2][:2], ['kill', 'mjobs-local-1-abc'])
        self.assertEqual(calls[-1][:3], ['rm', '-f', 'mjobs-local-1-abc'])
        with self.assertRaises(supervisor_mod.SupervisorError):
            runtime.kill_container('unrelated-container')
        with self.assertRaises(supervisor_mod.SupervisorError):
            runtime.remove_volume('unrelated-volume')
        with self.assertRaises(supervisor_mod.SupervisorError):
            runtime.start_container(['run', '-d', '--name', 'mjobs-local-1-a'], FAKE_JIT)


class DriftAndHygieneTests(unittest.TestCase):
    SOURCE_FILES = (
        'requirements.txt',
        'requirements.lock',
        '.github/test-requirements.txt',
        '.github/docs-requirements.txt',
        'pyproject.toml',
        'infra/local-runner/image/requirements.lock.txt',
    )

    def make_temp_repo(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        for relative in self.SOURCE_FILES:
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / relative, target)
        return root

    def test_actual_repository_passes_dependency_drift_check(self):
        errors = drift_mod.check_dependency_drift(
            ROOT,
            ROOT / 'infra/local-runner/versions.lock',
        )
        self.assertEqual(errors, [])

    def test_lf_and_crlf_fresh_checkouts_pass_drift_check_and_cli(self):
        lock = ROOT / 'infra/local-runner/versions.lock'
        for style in ('lf', 'crlf'):
            with self.subTest(style=style):
                root = self.make_temp_repo()
                for relative in self.SOURCE_FILES:
                    path = root / relative
                    data = path.read_bytes().replace(b'\r\n', b'\n').replace(b'\r', b'\n')
                    if style == 'crlf':
                        data = data.replace(b'\n', b'\r\n')
                    path.write_bytes(data)
                self.assertEqual(drift_mod.check_dependency_drift(root, lock), [])
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = drift_mod.main(['--root', str(root), '--lock', str(lock)])
                self.assertEqual(code, 0, out.getvalue())
                self.assertIn('Dependency drift check: PASS', out.getvalue())

    def test_dependency_files_have_explicit_lf_attributes(self):
        attrs = (ROOT / '.gitattributes').read_text(encoding='utf-8')
        for relative in (
            'requirements.txt',
            'requirements.lock',
            '.github/test-requirements.txt',
            '.github/docs-requirements.txt',
            'pyproject.toml',
            'infra/local-runner/image/requirements.lock.txt',
        ):
            self.assertIn(f'{relative} text eol=lf', attrs)

    def test_changed_added_or_removed_dependency_file_fails_closed(self):
        root = self.make_temp_repo()
        lock = ROOT / 'infra/local-runner/versions.lock'
        self.assertEqual(drift_mod.check_dependency_drift(root, lock), [])
        (root / 'requirements-dev.txt').write_text('evil==1.0\n', encoding='utf-8')
        self.assertTrue(any('not recorded' in e for e in drift_mod.check_dependency_drift(root, lock)))
        (root / 'requirements-dev.txt').unlink()
        (root / 'requirements.txt').write_text(
            (root / 'requirements.txt').read_text(encoding='utf-8') + 'newpkg==1.0\n',
            encoding='utf-8',
        )
        self.assertTrue(any('dependency drift' in e for e in drift_mod.check_dependency_drift(root, lock)))

    def test_missing_or_changed_image_lock_and_malformed_lock_fail_closed(self):
        root = self.make_temp_repo()
        lock = ROOT / 'infra/local-runner/versions.lock'
        (root / '.github/docs-requirements.txt').unlink()
        self.assertTrue(any('missing' in e for e in drift_mod.check_dependency_drift(root, lock)))
        shutil.copyfile(ROOT / '.github/docs-requirements.txt', root / '.github/docs-requirements.txt')
        image_lock = root / 'infra/local-runner/image/requirements.lock.txt'
        image_lock.write_text(image_lock.read_text(encoding='utf-8') + '# drift\n', encoding='utf-8')
        self.assertTrue(any('pinned image lock hash' in e for e in drift_mod.check_dependency_drift(root, lock)))
        bad = root / 'bad.lock'
        bad.write_text('{', encoding='utf-8')
        self.assertTrue(drift_mod.check_dependency_drift(root, bad))

    def test_staleness_age_and_scan_instructions(self):
        import datetime as dt

        now = dt.datetime(2026, 12, 31, tzinfo=dt.timezone.utc)
        self.assertAlmostEqual(
            staleness_mod.image_age_days('2026-12-01T00:00:00Z', now),
            30.0,
            places=3,
        )
        scan = (ROOT / 'infra/local-runner/scripts/Invoke-ImageScan.ps1').read_text(encoding='utf-8')
        self.assertIn('trivy', scan)
        self.assertIn('grype', scan)
        self.assertIn('HIGH', scan)
        self.assertIn('CRITICAL', scan)
        self.assertIn('exit-code 1', scan)
        windows = (ROOT / 'infra/local-runner/scripts/Start-LocalRunner.ps1').read_text(encoding='utf-8')
        self.assertIn('Credential Manager', windows)
        self.assertIn('StandardInput', windows)
        self.assertNotIn('\\$Pat', windows)
        self.assertNotIn('Write-Host', windows)

    def test_local_advisory_workflow_template_is_non_required_and_has_drift_step(self):
        self.assertFalse(
            (ROOT / '.github/workflows/ci-local-advisory.yml').exists(),
            'advisory workflow must stay deferred outside .github/workflows until activation',
        )
        workflow = yaml.load(
            (ROOT / 'infra/local-runner/workflows/ci-local-advisory.yml.template').read_text(
                encoding='utf-8'
            ),
            Loader=yaml.BaseLoader,
        )
        self.assertEqual(workflow['name'], 'Local CPU runner advisory')
        self.assertEqual(set(workflow['on']), {'push', 'merge_group', 'workflow_dispatch'})
        self.assertNotIn('pull_request', json.dumps(workflow['on']))
        self.assertEqual(workflow['on']['push'], {'branches': ['main']})
        self.assertEqual(workflow['permissions'], {'contents': 'read'})
        ci = yaml.load(
            (ROOT / '.github/workflows/ci.yml').read_text(encoding='utf-8'),
            Loader=yaml.BaseLoader,
        )
        self.assertEqual(set(ci['jobs']['required']['needs']), {'python', 'web', 'repository'})
        for job_id, job in workflow['jobs'].items():
            self.assertEqual(job['runs-on'], ['self-hosted', 'mjobs-local'])
            self.assertNotIn('secrets.', json.dumps(job))
            self.assertNotIn('environment', job)
            self.assertNotIn('permissions', job)
            self.assertFalse(any(
                'actions/cache' in str(step.get('uses', ''))
                for step in job.get('steps', [])
                if isinstance(step, dict)
            ))
        python_steps = workflow['jobs']['local-python']['steps']
        drift_steps = [
            step for step in python_steps
            if 'check_dependency_drift.py' in str(step.get('run', ''))
        ]
        self.assertEqual(len(drift_steps), 1)
        self.assertIn('/opt/mjobs/versions.lock', drift_steps[0]['run'])
        repo_steps = workflow['jobs']['local-repository']['steps']
        self.assertTrue(any(
            'check_dependency_drift.py' in str(step.get('run', ''))
            for step in repo_steps
        ))


class MaintenanceAndEgressTests(unittest.TestCase):
    def test_build_metadata_records_built_at_and_digest_without_starting_container(self):
        image_id = 'sha256:' + 'a' * 64
        repo_digest = 'sha256:' + 'b' * 64
        inspect_line = (
            f'{image_id}|2026-12-19T05:00:00.123Z|12345|'
            f'["mjobs-ci-runner@{repo_digest}"]\n'
        )
        calls = []

        def fake_runner(args, **kwargs):
            calls.append(list(args))
            return subprocess.CompletedProcess(args, 0, stdout=inspect_line, stderr='')

        metadata = build_mod.build_metadata(
            'mjobs-ci-runner:local',
            runner=fake_runner,
            built_at='2026-12-19T05:01:02Z',
        )
        self.assertEqual(metadata['built_at'], '2026-12-19T05:01:02Z')
        self.assertEqual(metadata['digest'], repo_digest)
        self.assertEqual(metadata['image_id'], image_id)
        self.assertEqual(metadata['image'], 'mjobs-ci-runner:local')
        self.assertEqual(metadata['runner_version'], '2.339.1')
        self.assertEqual(metadata['manifest'], '/opt/mjobs/manifest.txt')
        self.assertEqual(metadata['manifest_details']['apt_manifest_path'], '/opt/mjobs/apt-manifest.txt')
        defaulted = build_mod.build_metadata('mjobs-ci-runner:local', runner=fake_runner)
        self.assertEqual(defaulted['built_at'], defaulted['created_at'])
        self.assertEqual(defaulted['built_at'], '2026-12-19T05:00:00.123000Z')
        self.assertIn('image', calls[0])
        self.assertNotIn('run', calls[0])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'nested' / 'image-build.json'
            build_mod.write_metadata(path, metadata)
            written = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(written['digest'], repo_digest)
            self.assertEqual(written['built_at'], '2026-12-19T05:01:02Z')
        self.assertTrue(
            str(build_mod.DEFAULT_METADATA_PATH).replace('\\', '/').endswith(
                'MJobs-Local/runner/image-build.json'
            )
        )

    def test_build_metadata_falls_back_to_image_id_and_rejects_bad_image(self):
        image_id = 'sha256:' + 'c' * 64
        inspect_line = f'{image_id}|2026-12-19T05:00:00Z|99|[]\n'

        def fake_runner(args, **kwargs):
            return subprocess.CompletedProcess(args, 0, stdout=inspect_line, stderr='')

        metadata = build_mod.build_metadata(
            'mjobs-ci-runner:local', runner=fake_runner, built_at='2026-12-19T05:00:00Z'
        )
        self.assertEqual(metadata['digest'], image_id)

        def failing_runner(args, **kwargs):
            return subprocess.CompletedProcess(args, 1, stdout='', stderr='not found')

        with self.assertRaises(RuntimeError):
            build_mod.build_metadata('missing:tag', runner=failing_runner)
        template = json.loads(
            (ROOT / 'infra/local-runner/image-build.example.json').read_text(encoding='utf-8')
        )
        for field in (
            'built_at', 'digest', 'image', 'image_id', 'runner_version',
            'manifest', 'manifest_details', 'schema_version',
        ):
            self.assertIn(field, template)
        wrapper = (ROOT / 'infra/local-runner/scripts/Build-LocalRunnerImage.ps1').read_text(encoding='utf-8')
        self.assertIn('H:\\MJobs-Local\\runner\\image-build.json', wrapper)
        self.assertIn('build_runner_image.py', wrapper)
        self.assertNotIn('docker run', wrapper)

    def test_staleness_reads_metadata_and_reports_not_built_yet(self):
        with tempfile.TemporaryDirectory() as directory:
            metadata_path = Path(directory) / 'image-build.json'
            digest = 'sha256:' + 'd' * 64
            metadata_path.write_text(
                json.dumps({
                    'built_at': '2026-12-01T00:00:00Z',
                    'digest': digest,
                    'image': 'mjobs-ci-runner:local',
                }),
                encoding='utf-8',
            )
            inspect_line = f'{digest}|2026-12-01T00:00:00Z|{json.dumps(["mjobs-ci-runner@" + digest])}\n'
            with mock.patch.object(
                staleness_mod.subprocess,
                'run',
                return_value=subprocess.CompletedProcess([], 0, stdout=inspect_line, stderr=''),
            ):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = staleness_mod.main([
                        '--metadata', str(metadata_path),
                        '--now', '2026-12-10T00:00:00Z',
                    ])
                self.assertEqual(code, 0)
                self.assertIn('runner image age: 9.0 days', out.getvalue())
                self.assertIn(digest, out.getvalue())
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = staleness_mod.main([
                        '--metadata', str(metadata_path),
                        '--now', '2026-12-27T00:00:00Z',
                    ])
                self.assertEqual(code, 1)
                self.assertIn('25-day staleness alarm', out.getvalue())
            missing = Path(directory) / 'absent.json'
            with mock.patch.object(
                staleness_mod.subprocess,
                'run',
                return_value=subprocess.CompletedProcess([], 1, stdout='', stderr=''),
            ):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = staleness_mod.main(['--metadata', str(missing)])
            self.assertEqual(code, 2)
            self.assertIn('runner image age: not built yet', out.getvalue())
            with mock.patch.object(
                staleness_mod.subprocess,
                'run',
                return_value=subprocess.CompletedProcess([], 1, stdout='', stderr='not found'),
            ):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = staleness_mod.main(['--metadata', str(metadata_path)])
            self.assertEqual(code, 2)
            self.assertIn('runner image age: not built yet', out.getvalue())
            self.assertIn('local image missing', out.getvalue())
            wrong_digest = 'sha256:' + 'e' * 64
            mismatch_line = f'{wrong_digest}|2026-12-01T00:00:00Z|[]\n'
            with mock.patch.object(
                staleness_mod.subprocess,
                'run',
                return_value=subprocess.CompletedProcess([], 0, stdout=mismatch_line, stderr=''),
            ):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = staleness_mod.main(['--metadata', str(metadata_path)])
            self.assertEqual(code, 2)
            self.assertIn('metadata mismatch', out.getvalue())

    def test_negative_egress_probe_command_and_evaluation(self):
        args = egress_mod.build_probe_args(
            'mjobs-ci-runner:local',
            lan_targets=[('192.168.1.50', 445)],
            neighbour_targets=[('host.docker.internal', 9000)],
            nonce='abc123',
        )
        joined = ' '.join(args)
        self.assertEqual(args[0], 'run')
        for required in (
            '--rm', '--pull=never', '--init', '--read-only', '--cap-drop=ALL',
            'no-new-privileges:true', '--network mjobs-runners-internal',
            '--entrypoint /usr/bin/python3.12', 'mjobs-ci-runner:local',
            '192.168.1.50', 'host.docker.internal', 'gateway.docker.internal',
            '127.0.0.1', '169.254.169.254', 'example.com', 'api.github.com',
            'pypi.org', 'registry.npmjs.org', 'neighbour:host.docker.internal:9000',
            'https-github-api-zen', 'https-npm-ping', '/-/ping',
            'HTTPS_PROXY=http://mjobs-egress-proxy:3128',
        ):
            self.assertIn(required, joined)
        payload_text = args[-1]
        payload = json.loads(payload_text)
        direct_labels = {item['label'] for item in payload['direct_targets']}
        self.assertIn('loopback-127.0.0.1:2375', direct_labels)
        self.assertIn('host.docker.internal:9000', direct_labels)
        self.assertIn('host.docker.internal:9443', direct_labels)
        self.assertIn('gateway.docker.internal:9000', direct_labels)
        self.assertIn('neighbour:host.docker.internal:9000', direct_labels)
        self.assertEqual(payload['positive_https'][0]['host'], 'api.github.com')
        self.assertNotIn('--privileged', joined)
        self.assertNotIn('--network host', joined)
        self.assertNotIn('docker.sock', joined)
        self.assertNotIn(' -d ', ' ' + joined + ' ')
        self.assertNotIn('JIT', joined)

        raw = {
            'direct': [
                {'label': 'host.docker.internal:2375', 'reached': False, 'error': 'ConnectionRefusedError'},
                {'label': 'lan:192.168.1.50:445', 'reached': False, 'error': 'NetworkUnreachable'},
            ],
            'proxy': [
                {'group': 'negative_proxy', 'label': 'proxy-host-2375', 'status': 403},
                {'group': 'negative_proxy', 'label': 'proxy-example', 'status': 403},
                {'group': 'positive_proxy', 'label': 'proxy-github-api', 'status': 200},
            ],
            'https': [
                {'group': 'positive_https', 'label': 'https-github-api-zen', 'status': 200},
            ],
        }
        evaluation = egress_mod.evaluate_probe_results(raw)
        self.assertTrue(evaluation['passed'])
        self.assertTrue(all(evaluation['checks'].values()))
        raw['direct'][0]['reached'] = True
        self.assertFalse(egress_mod.evaluate_probe_results(raw)['passed'])
        raw['direct'][0]['reached'] = False
        raw['proxy'][0]['status'] = 200
        self.assertFalse(egress_mod.evaluate_probe_results(raw)['passed'])
        raw['proxy'][0]['status'] = 403
        raw['proxy'][2]['status'] = 503
        self.assertFalse(egress_mod.evaluate_probe_results(raw)['passed'])
        raw['proxy'][2]['status'] = 200
        raw['https'][0]['status'] = 503
        self.assertFalse(egress_mod.evaluate_probe_results(raw)['passed'])
        self.assertEqual(
            egress_mod.parse_target('192.168.1.50:445'),
            ('192.168.1.50', 445),
        )
        self.assertEqual(egress_mod.parse_target('192.168.1.50'), ('192.168.1.50', 445))
        self.assertEqual(
            egress_mod.parse_probe_output('log line\n' + json.dumps(raw) + '\n')['proxy'],
            raw['proxy'],
        )
        with self.assertRaises(ValueError):
            egress_mod.parse_probe_output('no json')

    def test_negative_egress_run_probe_mock_and_failure(self):
        raw = {
            'direct': [{'label': 'lan', 'reached': False}],
            'proxy': [
                {'group': 'negative_proxy', 'label': 'example', 'status': 403},
                {'group': 'positive_proxy', 'label': 'api', 'status': 200},
            ],
            'https': [
                {'group': 'positive_https', 'label': 'github', 'status': 200},
            ],
        }
        with mock.patch.object(
            egress_mod.subprocess,
            'run',
            return_value=subprocess.CompletedProcess([], 0, stdout=json.dumps(raw) + '\n', stderr=''),
        ):
            code, evidence = egress_mod.run_probe(
                'mjobs-ci-runner:local',
                lan_targets=[('192.168.1.50', 445)],
                nonce='abc123',
            )
        self.assertEqual(code, 0)
        self.assertTrue(evidence['passed'])
        self.assertEqual(evidence['probe_name'], 'mjobs-egress-probe-abc123')
        with mock.patch.object(
            egress_mod.subprocess,
            'run',
            return_value=subprocess.CompletedProcess([], 1, stdout='', stderr='denied'),
        ):
            code, evidence = egress_mod.run_probe(
                'mjobs-ci-runner:local',
                lan_targets=[('192.168.1.50', 445)],
                nonce='abc123',
            )
        self.assertEqual(code, 2)
        self.assertFalse(evidence['passed'])

    def test_addition_docs_cover_rollout_metadata_and_egress_test(self):
        readme = (ROOT / 'infra/local-runner/README.md').read_text(encoding='utf-8')
        for phrase in (
            'H:\\MJobs-Local\\runner\\image-build.json',
            'runner image age: N days',
            'runner image age: not built yet',
            'test_egress_negative.py',
            '--neighbour-target',
            'Build-LocalRunnerImage.ps1',
            'runner_version',
            'manifest',
            '~24h',
            'R1-R9',
            'all_external_contributors',
            'agents (MWorker/agents)',
            'Dylan approves changes',
            'node_release_signer_public_id',
            'ACTIONS_RUNNER_INPUT_JITCONFIG',
            'metadata mismatch',
            'cosmetic',
            'CRLF',
        ):
            self.assertIn(phrase, readme)
        raw = json.loads(
            (ROOT / 'infra/local-runner/config/runner.json').read_text(encoding='utf-8')
        )
        self.assertEqual(raw['rollout']['stage1a_default'], 'stage1_single')
        self.assertEqual(raw['rollout']['desktop_usability_measurement_hours'], 24)
        self.assertEqual(raw['rollout']['stage1b_scale_after_approval'], 'stage1_dual')

    def test_public_key_fingerprint_false_positive_is_explicitly_reviewed(self):
        ignore = (ROOT / '.gitleaksignore').read_text(encoding='utf-8')
        self.assertIn(
            '4c8378329972f0d043ba27eef971fc345027c52d:infra/local-runner/versions.lock:generic-api-key:37',
            ignore,
        )
        self.assertIn('Node.js release signing', ignore)


if __name__ == '__main__':
    unittest.main()
