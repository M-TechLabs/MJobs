"""Pure allow-list policy mirroring the reviewed Squid config.

The runtime enforcement is Squid on the internal runner network. This module
exists for static tests and documentation of the intended domain/IP rules; it
does not replace Squid or the runtime smoke test.
"""
from __future__ import annotations

import ipaddress


ALLOWED_DOMAINS = (
    'github.com',
    'api.github.com',
    'codeload.github.com',
    'actions.githubusercontent.com',
    'pipelines.actions.githubusercontent.com',
    'results-receiver.actions.githubusercontent.com',
    'githubusercontent.com',
    'objects.githubusercontent.com',
    'raw.githubusercontent.com',
    'blob.core.windows.net',
    'registry.npmjs.org',
    'pypi.org',
    'files.pythonhosted.org',
)

DENIED_NETWORKS = (
    ipaddress.ip_network('0.0.0.0/8'),
    ipaddress.ip_network('10.0.0.0/8'),
    ipaddress.ip_network('100.64.0.0/10'),
    ipaddress.ip_network('127.0.0.0/8'),
    ipaddress.ip_network('169.254.0.0/16'),
    ipaddress.ip_network('172.16.0.0/12'),
    ipaddress.ip_network('192.0.0.0/24'),
    ipaddress.ip_network('192.0.2.0/24'),
    ipaddress.ip_network('192.168.0.0/16'),
    ipaddress.ip_network('198.18.0.0/15'),
    ipaddress.ip_network('198.51.100.0/24'),
    ipaddress.ip_network('203.0.113.0/24'),
    ipaddress.ip_network('224.0.0.0/4'),
    ipaddress.ip_network('240.0.0.0/4'),
    ipaddress.ip_network('::1/128'),
    ipaddress.ip_network('::/128'),
    ipaddress.ip_network('fc00::/7'),
    ipaddress.ip_network('fe80::/10'),
    ipaddress.ip_network('ff00::/8'),
    ipaddress.ip_network('2001:db8::/32'),
)


def is_allowed_domain(host: str) -> bool:
    """Exact domain or subdomain match; suffix-spoofed names are denied."""
    normalized = host.strip().rstrip('.').lower()
    if not normalized or any(ch in normalized for ch in ' /\t\r\n:'):
        return False
    return any(
        normalized == allowed or normalized.endswith('.' + allowed)
        for allowed in ALLOWED_DOMAINS
    )


def is_denied_ip(value: str) -> bool:
    """Return True for private/link-local/host-gateway/reserved addresses."""
    try:
        address = ipaddress.ip_address(value.strip().strip('[]'))
    except ValueError:
        return True
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return any(address in network for network in DENIED_NETWORKS)
