"""Pure, fail-closed contract for the nonregistered two-slot B1 pilot."""
from dataclasses import dataclass
import ipaddress
import json
import math
import re

REPOSITORY = 'M-TechLabs/MJobs'
TOOLS_IMAGE = 'sha256:539b5b5f28eff774e5d3b45134afedf0da11e87b00835a670d7cb5808d779bb0'
RUNNER_TEMPLATE = 'sha256:a6112eb2efc48e7a459fca36fc65997c41c71d5d9e4b04a8f92284a59631e310'
PROXY_IMAGE = 'sha256:b71e2460b4e3ac385822fe75345006898e74d8951d643b9a9783ebd1ba3b9d25'
PROFILE = '0d799225232f029698bc6d8a5fddef2564c2351e05ea99d75f8b994d60b11606'
CPU = 1_900_000_000
MEMORY = 4 * 1024**3
PIDS = 512
TIMEOUT = 2100
OWNER_LABEL = 'io.mjobs.b1-db-pilot'
PILOT_LABELS = ('self-hosted', 'linux', 'x64', 'mjobs-local-pr', 'mjobs-local-pool', 'mjobs-b1-pilot')
# The only admitted pair. Labels route jobs; they never replace Request validation.
SLOT_SHARDS = {0: 5, 1: 4}


class Refusal(ValueError):
    pass


def exact_hex(value, size):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{%d}' % size, value) is not None


def image_id(value):
    return isinstance(value, str) and value.startswith('sha256:') and exact_hex(value[7:], 64)


def slot_labels(slot):
    """The six pilot labels plus the one selector for this slot's fixed shard."""
    if type(slot) is not int or slot not in SLOT_SHARDS:
        raise Refusal('two slots only')
    return PILOT_LABELS + (f'mjobs-b1-shard-{SLOT_SHARDS[slot]}',)


def verify_labels(labels, slot):
    """Exact per-slot labels for authenticated registration and assignment readback."""
    expected = slot_labels(slot)
    if (not isinstance(labels, list) or len(labels) != len(expected)
            or not all(isinstance(value, str) and value.isascii() for value in labels)
            or {value.lower() for value in labels} != set(expected)):
        raise Refusal('pilot registration/job labels mismatch; quarantine')
    return expected


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise Refusal('duplicate field')
        result[key] = value
    return result


@dataclass(frozen=True)
class Request:
    request_id: str
    mode: str
    repository: str
    source_sha: str
    source_ref: str
    profile_sha256: str
    slot: int
    shard: int
    run_id: int
    run_attempt: int
    postgres_template: bool

    @classmethod
    def parse(cls, raw):
        if not isinstance(raw, bytes) or not 0 < len(raw) <= 8192:
            raise Refusal('request size')
        try:
            value = json.loads(raw, object_pairs_hook=unique)
            if not isinstance(value, dict) or set(value) != set(cls.__dataclass_fields__):
                raise Refusal('request shape')
            result = cls(**value)
        except (TypeError, ValueError, UnicodeError):
            raise Refusal('invalid request') from None
        result.validate()
        return result

    def validate(self):
        if self.mode != 'qualification' or self.repository != REPOSITORY:
            raise Refusal('live work is not enabled')
        if not exact_hex(self.request_id, 32) or not exact_hex(self.source_sha, 40):
            raise Refusal('invalid identity')
        if (not isinstance(self.source_ref, str)
                or not re.fullmatch(r'refs/heads/[A-Za-z0-9][A-Za-z0-9_./-]{0,160}', self.source_ref)
                or any(x in self.source_ref for x in ('..', '//', '@{'))
                or self.source_ref.endswith(('/', '.', '.lock'))):
            raise Refusal('invalid source ref')
        if self.profile_sha256 != PROFILE:
            raise Refusal('unqualified scheduling profile')
        if type(self.slot) is not int or self.slot not in (0, 1):
            raise Refusal('two slots only')
        if type(self.shard) is not int or self.shard != SLOT_SHARDS[self.slot]:
            raise Refusal('fixed slot/shard pair is 0/5 and 1/4')
        if any(type(v) is not int or v < 1 for v in (self.run_id, self.run_attempt)):
            raise Refusal('invalid attribution')
        if self.postgres_template is not False:
            raise Refusal('template and dump work stays hosted')


def create_command(request, image, network):
    request.validate()
    if not image_id(image) or not exact_hex(network, 64):
        raise Refusal('immutable image and exact network required')
    return ['docker', 'create', '-i', '--pull=never', '--restart=no',
            '--name', f'b1-pilot-{request.request_id}-{request.slot}',
            '--label', f'{OWNER_LABEL}={request.request_id}',
            '--label', 'io.mjobs.ttl-seconds=3600', '--network', network,
            '--user', '1001:1001', '--cap-drop=ALL', '--security-opt=no-new-privileges:true',
            '--cpus', '1.9', '--memory', str(MEMORY), '--memory-swap', str(MEMORY),
            '--pids-limit', str(PIDS), image, 'qualify']


def verify_container(row, request, image, network):
    request.validate()
    if not image_id(image) or not exact_hex(network, 64):
        raise Refusal('invalid image/network identity')
    host = row['HostConfig']
    checks = [row['Image'] == image, row['Config']['User'] == '1001:1001',
              row['Config']['Entrypoint'] == ['/usr/local/bin/python', '-I', '/opt/mjobs/b1/runtime.py'],
              row['Config']['Cmd'] == ['qualify'], row['Config']['OpenStdin'] is True,
              row['Config'].get('Labels', {}).get(OWNER_LABEL) == request.request_id,
              host['NanoCpus'] == CPU, host['Memory'] == host['MemorySwap'] == MEMORY,
              host['PidsLimit'] == PIDS, host['CapDrop'] == ['ALL'], not host.get('CapAdd'),
              'no-new-privileges:true' in host['SecurityOpt'], not host['Privileged'],
              not row['Mounts'], not host.get('Binds'), not host.get('Tmpfs'),
              not host.get('PortBindings'), not host.get('Devices'), not host.get('DeviceRequests'),
              not host.get('VolumesFrom'), not host.get('ExtraHosts'),
              host['RestartPolicy']['Name'] == 'no',
              set(row['NetworkSettings']['Networks']) and len(row['NetworkSettings']['Networks']) == 1,
              all(n['NetworkID'] == network for n in row['NetworkSettings']['Networks'].values()),
              host.get('PidMode', '') == '', host.get('IpcMode') in ('private', ''),
              host.get('NetworkMode') != 'host']
    if not all(checks):
        raise Refusal('container isolation mismatch')


def verify_network(row, network, generation):
    if (not exact_hex(network, 64) or not exact_hex(generation, 32)
            or row['Id'] != network or row['Driver'] != 'bridge' or row['Internal'] is not True
            or row.get('EnableIPv6') or row.get('Labels', {}).get(OWNER_LABEL) != generation):
        raise Refusal('exact owned internal network required')


def host_probe_target(row, network, generation):
    """Host-side address of one owned, inspected bridge for a denial probe.

    Endpoint ``Gateway`` is blank on internal networks, so it is never used. This
    binds the address to the inspected network; it does not prove a listener.
    """
    try:
        if (not exact_hex(network, 64) or not exact_hex(generation, 32)
                or row['Id'] != network or row['Driver'] != 'bridge'
                or row['Labels'][OWNER_LABEL] != generation):
            raise Refusal('host probe needs the exact owned network')
        config, = row['IPAM']['Config']
        gateway, subnet = config['Gateway'], config['Subnet']
        if not isinstance(gateway, str) or not isinstance(subnet, str):
            raise Refusal('host probe target missing')
        address = ipaddress.IPv4Address(gateway)
        block = ipaddress.IPv4Network(subnet)
    except (KeyError, TypeError, ValueError):
        raise Refusal('host probe target missing or invalid') from None
    if address not in block or address in (block.network_address, block.broadcast_address):
        raise Refusal('host probe target outside its subnet')
    return str(address)


def capacity(rows, docker_cpus, docker_memory, host_cpu, free_memory, proxy_id=None):
    """Read-only admission; an existing proxy is counted once by its exact ID."""
    values = (docker_cpus, docker_memory, host_cpu, free_memory)
    if any(type(v) not in (float, int) or not math.isfinite(v) for v in values):
        raise Refusal('invalid capacity observations')
    cpu = 0
    memory = 0
    seen = set()
    proxy_seen = False
    for row in rows:
        ident, host = row['Id'], row['HostConfig']
        if ident in seen or host['NanoCpus'] <= 0 or host['Memory'] <= 0:
            raise Refusal('ambiguous or uncapped inventory')
        seen.add(ident)
        cpu += host['NanoCpus']
        memory += host['Memory']
        if ident == proxy_id:
            if (row['Image'] != PROXY_IMAGE or host['NanoCpus'] != 500_000_000
                    or host['Memory'] != 256 * 1024**2):
                raise Refusal('shared proxy identity or bounds mismatch')
            proxy_seen = True
    if proxy_id is not None and not proxy_seen:
        raise Refusal('shared proxy not present')
    cpu += 2 * CPU + 1_500_000_000 + (0 if proxy_seen else 500_000_000)
    memory += 2 * MEMORY + 4 * 1024**3 + (0 if proxy_seen else 256 * 1024**2)
    if (not math.isfinite(host_cpu) or not 0 <= host_cpu < 70 or free_memory < 12 * 1024**3
            or cpu > docker_cpus * 1e9 or memory > docker_memory):
        raise Refusal('capacity refused')
    return {'cpu_with_reserve': cpu / 1e9, 'memory_with_reserve': memory}
