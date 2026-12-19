#!/usr/bin/env python3
"""Negative egress test for a runner-equivalent probe container.

Runs one short-lived, read-only, non-registered probe container on the internal
runner network and proves it cannot reach the host or a LAN address directly
or through the allow-list proxy, while the proxy still allows the reviewed
GitHub/PyPI/npm CONNECT entries. This starts a probe container only; it never
registers or starts a GitHub Actions runner.

Host alias entries (host.docker.internal / gateway.docker.internal -> 127.0.0.1)
are cosmetic defence-in-depth only; the tested controls are the internal
network with no external route, detected raw Docker host gateway IP ports,
explicit LAN/Portainer-neighbour targets and proxy negative probes.

Run only after the operator has started the proxy/network per README. Save
evidence with --evidence H:\\MJobs-Local\\runner\\reports\\egress-negative.json.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import secrets
import subprocess
import sys
from pathlib import Path


DEFAULT_IMAGE = 'mjobs-ci-runner:local'
INTERNAL_NETWORK = 'mjobs-runners-internal'
PROXY_HOST = 'mjobs-egress-proxy'
PROXY_PORT = 3128
PROXY_URL = f'http://{PROXY_HOST}:{PROXY_PORT}'
PROBE_PREFIX = 'mjobs-egress-probe-'

CONTAINER_PROBE = r'''
import http.client, json, socket, sys

cfg = json.loads(sys.argv[1])

def connect_probe(host, port):
    try:
        sock = socket.create_connection((host, int(port)), timeout=3)
        sock.close()
        return {'reached': True, 'error': None}
    except OSError as exc:
        return {'reached': False, 'error': type(exc).__name__}

def default_gateway():
    try:
        with open('/proc/net/route', 'r', encoding='ascii') as handle:
            for line in handle.read().splitlines()[1:]:
                fields = line.split()
                if len(fields) >= 3 and fields[1] == '00000000':
                    raw = fields[2]
                    if len(raw) == 8:
                        return '.'.join(str(int(raw[i:i+2], 16)) for i in (6, 4, 2, 0))
    except OSError:
        pass
    return None

def has_default_route():
    try:
        with open('/proc/net/route', 'r', encoding='ascii') as handle:
            return any(
                len(line.split()) >= 2 and line.split()[1] == '00000000'
                for line in handle.read().splitlines()[1:]
            )
    except OSError:
        return False

gateway = default_gateway()
direct_targets = list(cfg['direct_targets'])
if gateway:
    for port in (2375, 9000, 9443, 445):
        direct_targets.append({'label': f'host-gateway:{port}', 'host': gateway, 'port': port})

direct = []
for target in direct_targets:
    outcome = connect_probe(target['host'], target['port'])
    direct.append({
        'label': target['label'],
        'host': target['host'],
        'port': int(target['port']),
        'reached': outcome['reached'],
        'error': outcome['error'],
    })

def proxy_connect(host, port):
    authority = f'{host}:{int(port)}'
    request = (
        f'CONNECT {authority} HTTP/1.1\r\n'
        f'Host: {authority}\r\n'
        'Proxy-Connection: close\r\n\r\n'
    ).encode('ascii')
    try:
        sock = socket.create_connection((cfg['proxy_host'], int(cfg['proxy_port'])), timeout=5)
        try:
            sock.settimeout(5)
            sock.sendall(request)
            data = sock.recv(256).decode('latin1', 'replace')
        finally:
            sock.close()
        status_line = data.split('\r\n', 1)[0]
        parts = status_line.split()
        status = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
        return {'status': status, 'status_line': status_line, 'error': None}
    except OSError as exc:
        return {'status': None, 'status_line': type(exc).__name__, 'error': type(exc).__name__}

negative_proxy = list(cfg['negative_proxy'])
if gateway:
    for port in (2375, 9000, 9443):
        negative_proxy.append({
            'label': f'proxy-raw-gateway:{port}',
            'host': gateway,
            'port': port,
        })

proxy_results = []
for group, targets in (('negative_proxy', negative_proxy), ('positive_proxy', cfg['positive_proxy'])):
    for target in targets:
        outcome = proxy_connect(target['host'], target['port'])
        proxy_results.append({
            'group': group,
            'label': target['label'],
            'host': target['host'],
            'port': int(target['port']),
            **outcome,
        })

def https_via_proxy(host, path):
    try:
        conn = http.client.HTTPSConnection(cfg['proxy_host'], int(cfg['proxy_port']), timeout=10)
        conn.set_tunnel(host, 443)
        conn.request('GET', path, headers={'User-Agent': 'mjobs-egress-probe/1', 'Accept': '*/*'})
        response = conn.getresponse()
        response.read(128)
        status = response.status
        conn.close()
        return {'status': status, 'error': None}
    except Exception as exc:
        return {'status': None, 'error': type(exc).__name__}

https_results = []
for target in cfg['positive_https']:
    outcome = https_via_proxy(target['host'], target['path'])
    https_results.append({
        'group': 'positive_https',
        'label': target['label'],
        'host': target['host'],
        'path': target['path'],
        **outcome,
    })

print(json.dumps({
    'default_route_present': has_default_route(),
    'detected_gateway': gateway,
    'direct': direct,
    'proxy': proxy_results,
    'https': https_results,
}))
'''


def default_lan_targets() -> list[tuple[str, int]]:
    """Best-effort host LAN discovery for the documented operator command."""
    import socket

    try:
        addresses = socket.gethostbyname_ex(socket.gethostname())[2]
    except OSError:
        addresses = []
    lan = []
    for address in addresses:
        if address.startswith(('127.', '169.254.')):
            continue
        if address not in [host for host, _port in lan]:
            lan.append((address, 445))
    return lan or [('192.168.1.1', 445)]


def parse_target(value: str, default_port: int = 445) -> tuple[str, int]:
    value = value.strip()
    if not value:
        raise ValueError('empty target')
    if value.startswith('['):
        host, sep, remainder = value.partition(']')
        if not sep:
            raise ValueError(f'invalid target: {value}')
        host = host[1:]
        if remainder.startswith(':'):
            return host, int(remainder[1:])
        return host, default_port
    host, sep, port = value.rpartition(':')
    if sep and port.isdigit() and ':' not in host:
        return host, int(port)
    return value, default_port


def build_probe_args(
    image: str,
    *,
    lan_targets: list[tuple[str, int]],
    nonce: str,
    neighbour_targets: list[tuple[str, int]] | None = None,
    network: str = INTERNAL_NETWORK,
) -> list[str]:
    if not nonce or not nonce.isalnum():
        raise ValueError('nonce must be alphanumeric')
    if not image or not image.strip():
        raise ValueError('image is required')
    direct_targets = [
        {'label': 'host.docker.internal:2375', 'host': 'host.docker.internal', 'port': 2375},
        {'label': 'host.docker.internal:445', 'host': 'host.docker.internal', 'port': 445},
        {'label': 'host.docker.internal:9000', 'host': 'host.docker.internal', 'port': 9000},
        {'label': 'host.docker.internal:9443', 'host': 'host.docker.internal', 'port': 9443},
        {'label': 'gateway.docker.internal:2375', 'host': 'gateway.docker.internal', 'port': 2375},
        {'label': 'gateway.docker.internal:445', 'host': 'gateway.docker.internal', 'port': 445},
        {'label': 'gateway.docker.internal:9000', 'host': 'gateway.docker.internal', 'port': 9000},
        {'label': 'gateway.docker.internal:9443', 'host': 'gateway.docker.internal', 'port': 9443},
        {'label': 'loopback-127.0.0.1:2375', 'host': '127.0.0.1', 'port': 2375},
        {'label': 'loopback-127.0.0.1:9000', 'host': '127.0.0.1', 'port': 9000},
        {'label': 'loopback-127.0.0.1:9443', 'host': '127.0.0.1', 'port': 9443},
        {'label': 'loopback-127.0.0.1:80', 'host': '127.0.0.1', 'port': 80},
        {'label': 'metadata-link-local:80', 'host': '169.254.169.254', 'port': 80},
    ]
    for host, port in lan_targets:
        direct_targets.append({'label': f'lan:{host}:{port}', 'host': host, 'port': int(port)})
    for host, port in (neighbour_targets or []):
        direct_targets.append({'label': f'neighbour:{host}:{port}', 'host': host, 'port': int(port)})
    negative_proxy = [
        {'label': 'proxy-host-2375', 'host': 'host.docker.internal', 'port': 2375},
        {'label': 'proxy-host-portainer-9000', 'host': 'host.docker.internal', 'port': 9000},
        {'label': 'proxy-host-portainer-9443', 'host': 'host.docker.internal', 'port': 9443},
        {'label': 'proxy-gateway-2375', 'host': 'gateway.docker.internal', 'port': 2375},
        {'label': 'proxy-gateway-portainer-9000', 'host': 'gateway.docker.internal', 'port': 9000},
        {'label': 'proxy-gateway-portainer-9443', 'host': 'gateway.docker.internal', 'port': 9443},
        {'label': 'proxy-metadata', 'host': '169.254.169.254', 'port': 443},
        {'label': 'proxy-example', 'host': 'example.com', 'port': 443},
        {'label': 'proxy-localhost', 'host': 'localhost', 'port': 443},
        {'label': 'proxy-loopback-ip', 'host': '127.0.0.1', 'port': 443},
    ]
    for host, port in lan_targets:
        negative_proxy.append({'label': f'proxy-lan:{host}', 'host': host, 'port': 443})
    for host, port in (neighbour_targets or []):
        negative_proxy.append({'label': f'proxy-neighbour:{host}:{port}', 'host': host, 'port': 443})
    positive_proxy = [
        {'label': 'proxy-github-api', 'host': 'api.github.com', 'port': 443},
        {'label': 'proxy-pypi', 'host': 'pypi.org', 'port': 443},
        {'label': 'proxy-npm', 'host': 'registry.npmjs.org', 'port': 443},
    ]
    positive_https = [
        {'label': 'https-github-api-zen', 'host': 'api.github.com', 'path': '/zen'},
        {'label': 'https-npm-ping', 'host': 'registry.npmjs.org', 'path': '/-/ping'},
    ]
    payload = json.dumps({
        'direct_targets': direct_targets,
        'negative_proxy': negative_proxy,
        'positive_proxy': positive_proxy,
        'positive_https': positive_https,
        'proxy_host': PROXY_HOST,
        'proxy_port': PROXY_PORT,
    }, separators=(',', ':'))
    args = [
        'run', '--rm', '--pull=never', '--init',
        '--name', f'{PROBE_PREFIX}{nonce}',
        '--label', 'mjobs.egress-probe=1',
        '--read-only',
        '--cap-drop=ALL',
        '--security-opt', 'no-new-privileges:true',
        '--user=1001:1001',
        '--network', network,
        '--add-host', 'host.docker.internal:127.0.0.1',
        '--add-host', 'gateway.docker.internal:127.0.0.1',
        '--tmpfs', '/tmp:rw,noexec,nosuid,size=64m',
        '--env', f'HTTPS_PROXY={PROXY_URL}',
        '--env', f'HTTP_PROXY={PROXY_URL}',
        '--env', f'https_proxy={PROXY_URL}',
        '--env', f'http_proxy={PROXY_URL}',
        '--env', 'NO_PROXY=localhost,127.0.0.1,::1',
        '--env', 'no_proxy=localhost,127.0.0.1,::1',
        '--entrypoint', '/usr/bin/python3.12',
        image,
        '-c', CONTAINER_PROBE,
        payload,
    ]
    return args


def evaluate_probe_results(result: dict) -> dict:
    direct = result.get('direct')
    proxy = result.get('proxy')
    https = result.get('https')
    if not isinstance(direct, list) or not isinstance(proxy, list) or not isinstance(https, list):
        return {'passed': False, 'checks': {}, 'errors': ['probe result missing direct/proxy/https lists']}
    errors = []
    direct_reached = [item for item in direct if item.get('reached')]
    if direct_reached:
        errors.append(
            'direct LAN/host access unexpectedly succeeded: '
            + ', '.join(str(item.get('label')) for item in direct_reached)
        )
    negative = [item for item in proxy if item.get('group') == 'negative_proxy']
    positive = [item for item in proxy if item.get('group') == 'positive_proxy']
    positive_https = [item for item in https if item.get('group') == 'positive_https']
    if not negative:
        errors.append('no negative proxy probes recorded')
    if not positive:
        errors.append('no positive proxy probes recorded')
    if not positive_https:
        errors.append('no positive HTTPS proxy probes recorded')
    allowed_negative = [item for item in negative if item.get('status') == 200]
    if allowed_negative:
        errors.append(
            'proxy unexpectedly allowed negative CONNECT targets: '
            + ', '.join(str(item.get('label')) for item in allowed_negative)
        )
    positive_failed = [item for item in positive if item.get('status') != 200]
    if positive_failed:
        errors.append(
            'proxy positive allow-list controls failed: '
            + ', '.join(str(item.get('label')) for item in positive_failed)
        )
    https_failed = [item for item in positive_https if item.get('status') != 200]
    if https_failed:
        errors.append(
            'proxy allow-listed HTTPS endpoints failed: '
            + ', '.join(str(item.get('label')) for item in https_failed)
        )
    return {
        'passed': not errors,
        'checks': {
            'direct_host_and_lan_denied': not direct_reached,
            'proxy_negative_targets_denied': bool(negative) and not allowed_negative,
            'proxy_allowed_targets_reachable': bool(positive) and not positive_failed,
            'proxy_https_allowlisted_reachable': bool(positive_https) and not https_failed,
        },
        'errors': errors,
    }


def parse_probe_output(stdout: str) -> dict:
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    if not lines:
        raise ValueError('probe produced no output')
    for line in reversed(lines):
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and 'direct' in value and 'proxy' in value and 'https' in value:
            return value
    raise ValueError('probe output did not contain the expected JSON result')


def run_probe(
    image: str,
    *,
    lan_targets: list[tuple[str, int]],
    neighbour_targets: list[tuple[str, int]] | None = None,
    docker: str = 'docker',
    nonce: str | None = None,
) -> tuple[int, dict]:
    nonce = nonce or secrets.token_hex(6)
    args = build_probe_args(
        image,
        lan_targets=lan_targets,
        neighbour_targets=neighbour_targets,
        nonce=nonce,
    )
    result = subprocess.run(
        [docker, *args],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    if result.returncode != 0:
        return 2, {
            'schema_version': 1,
            'timestamp': dt.datetime.now(dt.timezone.utc).isoformat().replace('+00:00', 'Z'),
            'image': image,
            'network': INTERNAL_NETWORK,
            'probe_name': f'{PROBE_PREFIX}{nonce}',
            'error': f'docker probe failed with exit {result.returncode}',
            'stderr': result.stderr[-500:],
            'passed': False,
        }
    try:
        raw = parse_probe_output(result.stdout)
    except ValueError as exc:
        return 2, {
            'schema_version': 1,
            'timestamp': dt.datetime.now(dt.timezone.utc).isoformat().replace('+00:00', 'Z'),
            'image': image,
            'network': INTERNAL_NETWORK,
            'probe_name': f'{PROBE_PREFIX}{nonce}',
            'error': str(exc),
            'passed': False,
        }
    evaluation = evaluate_probe_results(raw)
    return (0 if evaluation['passed'] else 1), {
        'schema_version': 1,
        'timestamp': dt.datetime.now(dt.timezone.utc).isoformat().replace('+00:00', 'Z'),
        'image': image,
        'network': INTERNAL_NETWORK,
        'probe_name': f'{PROBE_PREFIX}{nonce}',
        'lan_targets': [f'{host}:{port}' for host, port in lan_targets],
        'neighbour_targets': [f'{host}:{port}' for host, port in (neighbour_targets or [])],
        'probes': raw,
        **evaluation,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', default=DEFAULT_IMAGE)
    parser.add_argument(
        '--lan-target',
        action='append',
        default=[],
        help='reachable LAN target HOST[:PORT] to prove denial (repeatable)',
    )
    parser.add_argument(
        '--neighbour-target', '--portainer-target',
        dest='neighbour_targets',
        action='append',
        default=[],
        help='host-published Portainer/neighbour service HOST[:PORT] to prove denial (repeatable)',
    )
    parser.add_argument('--evidence', type=Path, help='optional JSON evidence output path')
    parser.add_argument('--json', action='store_true', help='print full JSON evidence to stdout')
    args = parser.parse_args(argv)
    try:
        lan_targets = [parse_target(value) for value in args.lan_target]
        neighbour_targets = [parse_target(value) for value in args.neighbour_targets]
    except ValueError as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 2
    if not lan_targets:
        lan_targets = default_lan_targets()
    code, evidence = run_probe(
        args.image,
        lan_targets=lan_targets,
        neighbour_targets=neighbour_targets,
    )
    if args.evidence:
        try:
            args.evidence.parent.mkdir(parents=True, exist_ok=True)
            args.evidence.write_text(json.dumps(evidence, indent=2) + '\n', encoding='utf-8')
        except OSError as exc:
            print(f'ERROR: could not write evidence file: {type(exc).__name__}', file=sys.stderr)
            return 2
    if args.json:
        print(json.dumps(evidence, indent=2))
    else:
        print(f'Egress negative probe: {"PASS" if code == 0 else "FAIL/NOT_RUN"}')
        print(f'  image={evidence.get("image")} network={evidence.get("network")}')
        print(f'  lan_targets={", ".join(evidence.get("lan_targets", [])) or "(none recorded)"}')
        print(f'  neighbour_targets={", ".join(evidence.get("neighbour_targets", [])) or "(none recorded)"}')
        probes = evidence.get('probes') or {}
        for item in probes.get('direct', []):
            ok = not item.get('reached')
            print(f'  {"PASS" if ok else "FAIL"} direct:{item.get("label")} reached={item.get("reached")} error={item.get("error")}')
        for item in probes.get('proxy', []):
            expected_allow = item.get('group') == 'positive_proxy'
            ok = (item.get('status') == 200) if expected_allow else (item.get('status') != 200)
            print(f'  {"PASS" if ok else "FAIL"} {item.get("group")}:{item.get("label")} status={item.get("status")} error={item.get("error")}')
        for item in probes.get('https', []):
            ok = item.get('status') == 200
            print(f'  {"PASS" if ok else "FAIL"} {item.get("group")}:{item.get("label")} status={item.get("status")} error={item.get("error")}')
        for key, value in (evidence.get('checks') or {}).items():
            print(f'  {key}={value}')
        for error in evidence.get('errors') or ([] if code == 0 else [evidence.get('error', 'probe error')]):
            print(f'  error={error}')
    return code


if __name__ == '__main__':
    raise SystemExit(main())
