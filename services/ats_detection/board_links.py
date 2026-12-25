"""Pure structural ATS board evidence; no network or employer authority."""
import re
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup

_WORKABLE_TENANT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}\Z")
_WORKABLE_RESERVED = frozenset({"apply", "jobs", "www", "api", "j"})
_WORKABLE_SHORTCODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{4,39}\Z")
_RECRUITEE_TENANT = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\Z")
_RECRUITEE_RESERVED = frozenset({
    "www", "api", "app", "docs", "help", "status", "blog", "legal", "trust",
})
_RECRUITEE_SLUG = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,118}[A-Za-z0-9])?\Z")


def _safe_provider_url(page_url, raw):
    try:
        parsed = urlsplit(urljoin(page_url, raw))
    except ValueError:
        return None
    if (parsed.scheme != "https" or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.port not in (None, 443) or parsed.fragment):
        return None
    return parsed


def workable_tenant_identifier(value):
    """Return one canonical Workable board tenant, or fail closed."""
    if (not isinstance(value, str)
            or not _WORKABLE_TENANT.fullmatch(value)
            or value.casefold() in _WORKABLE_RESERVED):
        raise ValueError("WORKABLE_BOARD_TENANT_INVALID")
    return value.casefold()


def recruitee_tenant_identity(value):
    """Return one canonical Recruitee tenant subdomain, or fail closed."""
    if (not isinstance(value, str)
            or not _RECRUITEE_TENANT.fullmatch(value)
            or value.casefold() in _RECRUITEE_RESERVED):
        raise ValueError("RECRUITEE_BOARD_TENANT_INVALID")
    return value.casefold()


def workable_board_tenants(page_url, html, *, tags=('a', 'iframe', 'script')):
    """Tenants from exact Workable public board/application/widget URLs."""
    tenants = set()
    soup = BeautifulSoup(str(html or '')[:2_000_000], 'html.parser')
    for tag in soup.find_all(tags):
        raw = tag.get('href') if tag.name == 'a' else tag.get('src')
        if not isinstance(raw, str):
            continue
        parsed = _safe_provider_url(page_url, raw)
        if parsed is None:
            continue
        host = parsed.hostname.casefold()
        parts = [part for part in parsed.path.split('/') if part]
        if host == 'apply.workable.com':
            if len(parts) == 1:
                candidate = parts[0]
            elif (len(parts) in (3, 4) and parts[1] == 'j'
                  and _WORKABLE_SHORTCODE.fullmatch(parts[2])
                  and (len(parts) == 3 or parts[3] == 'apply')):
                candidate = parts[0]
            else:
                continue
        elif host == 'jobs.workable.com':
            if len(parts) == 1:
                candidate = parts[0]
            elif len(parts) == 2 and parts[1] == 'widget.js':
                candidate = parts[0]
            else:
                continue
        else:
            continue
        tenants.add(workable_tenant_identifier(candidate))
    return tenants


def recruitee_board_tenants(page_url, html, *, tags=('a', 'iframe', 'script')):
    """Tenants from exact https://<tenant>.recruitee.com public board URLs."""
    tenants = set()
    soup = BeautifulSoup(str(html or '')[:2_000_000], 'html.parser')
    for tag in soup.find_all(tags):
        raw = tag.get('href') if tag.name == 'a' else tag.get('src')
        if not isinstance(raw, str):
            continue
        parsed = _safe_provider_url(page_url, raw)
        if parsed is None:
            continue
        host = parsed.hostname.casefold()
        suffix = '.recruitee.com'
        if not host.endswith(suffix):
            continue
        tenant = host[:-len(suffix)]
        if '.' in tenant or not tenant:
            continue
        parts = [part for part in parsed.path.split('/') if part]
        job_route = (len(parts) == 2 and parts[0] == 'o'
                     and _RECRUITEE_SLUG.fullmatch(parts[1]))
        apply_route = (len(parts) == 4 and parts[0] == 'o'
                       and _RECRUITEE_SLUG.fullmatch(parts[1])
                       and parts[2:] == ['c', 'new'])
        if parts and not (job_route or apply_route):
            continue
        tenants.add(recruitee_tenant_identity(tenant))
    return tenants


def lever_board_tenants(page_url, html, *, tags=('a','iframe','script')):
    """Region-qualified identities from exact public Lever board/listing URLs."""
    from services.discovery.sources.lever import tenant_identity
    tenants = set()
    soup = BeautifulSoup(str(html or '')[:2_000_000],'html.parser')
    for tag in soup.find_all(tags):
        raw = tag.get('href') if tag.name == 'a' else tag.get('src')
        if not isinstance(raw,str):
            continue
        url = urlsplit(urljoin(page_url,raw))
        instance = {'jobs.lever.co':'global','jobs.eu.lever.co':'eu'}.get(url.hostname)
        if (not instance or url.scheme!='https' or url.username is not None
                or url.password is not None or url.port is not None or url.fragment):
            continue
        parts = url.path.strip('/').split('/')
        if len(parts)==1 or (len(parts) in (2,3) and
                re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',parts[1],re.I)
                and (len(parts)==2 or parts[2]=='apply')):
            tenants.add(tenant_identity(instance+':'+parts[0]))
    return tenants


def greenhouse_board_tenants(page_url, html, *, tags=('a', 'iframe', 'script')):
    tenants = set()
    soup = BeautifulSoup(str(html or '')[:2_000_000], 'html.parser')
    for tag in soup.find_all(tags):
        raw = tag.get('href') if tag.name == 'a' else tag.get('src')
        if not isinstance(raw, str):
            continue
        url = urlsplit(urljoin(page_url, raw))
        if (url.scheme != 'https' or url.hostname not in {'boards.greenhouse.io', 'job-boards.greenhouse.io'}
                or url.username is not None or url.password is not None or url.port not in (None, 443)):
            continue
        parts = url.path.strip('/').split('/')
        if url.path in ('/embed/job_board', '/embed/job_board/js'):
            candidates = parse_qs(url.query).get('for', [])
            if len(candidates) != 1:
                raise ValueError('GREENHOUSE_BOARD_TENANT_INVALID')
        elif len(parts) == 1 or (len(parts) == 3 and parts[1] == 'jobs' and parts[2].isdigit()):
            candidates = [parts[0]]
        else:
            continue
        for candidate in candidates:
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}', candidate):
                raise ValueError('GREENHOUSE_BOARD_TENANT_INVALID')
            tenants.add(candidate.casefold())
    return tenants


def _path_board_tenants(page_url, html, host, *, tags=('a', 'iframe', 'script')):
    """Extract one tenant only from exact provider-owned public board URLs."""
    tenants = set()
    soup = BeautifulSoup(str(html or '')[:2_000_000], 'html.parser')
    for tag in soup.find_all(tags):
        raw = tag.get('href') if tag.name == 'a' else tag.get('src')
        if not isinstance(raw, str):
            continue
        try:
            url = urlsplit(urljoin(page_url, raw))
            if (url.scheme != 'https' or url.hostname != host or url.username is not None
                    or url.password is not None or url.port not in (None, 443)
                    or url.query or url.fragment or '\\' in raw):
                continue
            parts = url.path.split('/')
        except (TypeError, ValueError):
            continue
        if (len(parts) < 2 or parts[0] != '' or not re.fullmatch(
                r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}', parts[1])
                or any(part in {'', '.', '..'} for part in parts[1:])):
            continue
        tenants.add(parts[1].casefold())
    return tenants


def ashby_board_tenants(page_url, html, *, tags=('a', 'iframe', 'script')):
    return _path_board_tenants(page_url, html, 'jobs.ashbyhq.com', tags=tags)


def smartrecruiters_board_tenants(page_url, html, *, tags=('a', 'iframe', 'script')):
    return _path_board_tenants(page_url, html, 'jobs.smartrecruiters.com', tags=tags)


BOARD_TENANT_PARSERS = {
    'ashby': ashby_board_tenants,
    'greenhouse': greenhouse_board_tenants,
    'lever': lever_board_tenants,
    'recruitee': recruitee_board_tenants,
    'workable': workable_board_tenants,
    'smartrecruiters': smartrecruiters_board_tenants,
}
