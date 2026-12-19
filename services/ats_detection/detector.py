"""Deterministic ATS identification from already-fetched public page evidence."""
from __future__ import annotations

from dataclasses import dataclass, field
from html import escape as html_escape
import json
import re
from typing import Literal
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from services.ats_detection.board_links import greenhouse_board_tenants, lever_board_tenants
from services.ats_detection.providers.adp_recruiting import ADP_RECRUITING_ADAPTER
from services.ats_detection.providers.applicantpro import APPLICANTPRO_ADAPTER
from services.ats_detection.providers.ashby import ASHBY_ADAPTER
from services.ats_detection.providers.bamboohr import BAMBOOHR_ADAPTER
from services.ats_detection.providers.breezy import BREEZY_ADAPTER
from services.ats_detection.providers.dayforce import DAYFORCE_ADAPTER
from services.ats_detection.providers.greenhouse import GREENHOUSE_ADAPTER
from services.ats_detection.providers.icims import ICIMS_ADAPTER
from services.ats_detection.providers.jazzhr import JAZZHR_ADAPTER
from services.ats_detection.providers.jobvite import JOBVITE_ADAPTER
from services.ats_detection.providers.lever import LEVER_ADAPTER
from services.ats_detection.providers.neogov import NEOGOV_ADAPTER
from services.ats_detection.providers.oracle_taleo import ORACLE_TALEO_ADAPTER
from services.ats_detection.providers.paycom import PAYCOM_ADAPTER
from services.ats_detection.providers.paylocity import PAYLOCITY_ADAPTER
from services.ats_detection.providers.recruitee import RECRUITEE_ADAPTER
from services.ats_detection.providers.smartrecruiters import SMARTRECRUITERS_ADAPTER
from services.ats_detection.providers.successfactors import SUCCESSFACTORS_ADAPTER
from services.ats_detection.providers.teamtailor import TEAMTAILOR_ADAPTER
from services.ats_detection.providers.ukg import UKG_ADAPTER
from services.ats_detection.providers.workable import WORKABLE_ADAPTER
from services.ats_detection.providers.workday import WORKDAY_ADAPTER


@dataclass(frozen=True)
class _Signature:
    provider: str
    hosts: tuple[str, ...] = ()
    patterns: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ATSDetectionCandidate:
    provider: str
    confidence: float
    evidence: tuple[str, ...]


@dataclass(frozen=True)
class ATSDetectionResult:
    status: str
    provider: str | None
    confidence: float
    visible_careers_url: str
    evidence: tuple[str, ...]
    candidates: tuple[ATSDetectionCandidate, ...]
    application_supported: bool = False
    tenant: str | None = None
    authoritative_enrollment: bool = False

    @property
    def support_status(self) -> str:
        """Detection is never application support; report that explicitly."""
        return "SUPPORTED" if self.application_supported else "UNSUPPORTED"


@dataclass(frozen=True)
class ATSDetectionAdvisory:
    """Authority-neutral sidecar for a recognized URL from a completed fetch."""

    provider: str
    signal: Literal["FETCHED_URL"] = field(default="FETCHED_URL", init=False)
    advisory: Literal[True] = field(default=True, init=False)


_FETCHED_URL_SIGNALS = frozenset({"HOSTNAME", "REDIRECT_HOSTNAME", "URL_STRUCTURE"})


def fetched_url_advisory(detection: ATSDetectionResult) -> ATSDetectionAdvisory | None:
    """Return separate advice only for exact URL-only ATS detection evidence.

    This never augments or changes classification, candidates, confidence,
    evidence, enrollment, or application support.
    """
    if (not isinstance(detection, ATSDetectionResult)
            or detection.status != "MATCH"
            or detection.provider not in KNOWN_ATS_PROVIDERS
            or not detection.evidence
            or not set(detection.evidence).issubset(_FETCHED_URL_SIGNALS)):
        return None
    return ATSDetectionAdvisory(provider=detection.provider)


def project_verified_fetch_advisory(
        detection: ATSDetectionResult,
        observed: ATSDetectionAdvisory | None) -> ATSDetectionAdvisory | None:
    """Consume typed verified-fetch advice only when it agrees with detection.

    The observed advisory must be a typed ``ATSDetectionAdvisory``, never a raw
    string, mapping or static markup hint. The detector's own URL-only evidence
    contract must independently support the same provider; mismatched,
    ambiguous, NO_MATCH and markup-only detections yield no advice. The input
    detection is never mutated and its confidence, evidence, authority,
    enrollment and application support are unchanged.
    """
    if (not isinstance(detection, ATSDetectionResult)
            or not isinstance(observed, ATSDetectionAdvisory)):
        return None
    if (observed.signal != "FETCHED_URL" or observed.advisory is not True
            or observed.provider not in KNOWN_ATS_PROVIDERS):
        return None
    base = fetched_url_advisory(detection)
    if base is None or base.provider != observed.provider:
        return None
    return ATSDetectionAdvisory(provider=base.provider)


_SIGNATURES = (
    _Signature(GREENHOUSE_ADAPTER.provider_id, GREENHOUSE_ADAPTER.host_suffixes,
               GREENHOUSE_ADAPTER.url_patterns),
    _Signature(LEVER_ADAPTER.provider_id, LEVER_ADAPTER.host_suffixes,
               LEVER_ADAPTER.url_patterns),
    _Signature(ASHBY_ADAPTER.provider_id, ASHBY_ADAPTER.host_suffixes,
               ASHBY_ADAPTER.url_patterns),
    _Signature(SMARTRECRUITERS_ADAPTER.provider_id, SMARTRECRUITERS_ADAPTER.host_suffixes,
               SMARTRECRUITERS_ADAPTER.url_patterns),
    _Signature(WORKABLE_ADAPTER.provider_id, WORKABLE_ADAPTER.host_suffixes,
               WORKABLE_ADAPTER.url_patterns),
    _Signature(WORKDAY_ADAPTER.provider_id, WORKDAY_ADAPTER.host_suffixes,
               WORKDAY_ADAPTER.url_patterns),
    _Signature(JOBVITE_ADAPTER.provider_id, JOBVITE_ADAPTER.host_suffixes,
               JOBVITE_ADAPTER.url_patterns),
    _Signature(BAMBOOHR_ADAPTER.provider_id, BAMBOOHR_ADAPTER.host_suffixes,
               BAMBOOHR_ADAPTER.url_patterns),
    _Signature(RECRUITEE_ADAPTER.provider_id, RECRUITEE_ADAPTER.host_suffixes,
               RECRUITEE_ADAPTER.url_patterns),
    _Signature(TEAMTAILOR_ADAPTER.provider_id, TEAMTAILOR_ADAPTER.host_suffixes,
               TEAMTAILOR_ADAPTER.url_patterns),
    _Signature(BREEZY_ADAPTER.provider_id, BREEZY_ADAPTER.host_suffixes,
               BREEZY_ADAPTER.url_patterns),
    _Signature(ICIMS_ADAPTER.provider_id, ICIMS_ADAPTER.host_suffixes,
               ICIMS_ADAPTER.url_patterns),
    _Signature(ORACLE_TALEO_ADAPTER.provider_id, ORACLE_TALEO_ADAPTER.host_suffixes,
               ORACLE_TALEO_ADAPTER.url_patterns),
    _Signature(SUCCESSFACTORS_ADAPTER.provider_id, SUCCESSFACTORS_ADAPTER.host_suffixes,
               SUCCESSFACTORS_ADAPTER.url_patterns),
    _Signature(DAYFORCE_ADAPTER.provider_id, DAYFORCE_ADAPTER.host_suffixes,
               DAYFORCE_ADAPTER.url_patterns),
    _Signature(ADP_RECRUITING_ADAPTER.provider_id, ADP_RECRUITING_ADAPTER.host_suffixes,
               ADP_RECRUITING_ADAPTER.url_patterns),
    _Signature(JAZZHR_ADAPTER.provider_id, JAZZHR_ADAPTER.host_suffixes,
               JAZZHR_ADAPTER.url_patterns),
    _Signature(APPLICANTPRO_ADAPTER.provider_id, APPLICANTPRO_ADAPTER.host_suffixes,
               APPLICANTPRO_ADAPTER.url_patterns),
    _Signature(UKG_ADAPTER.provider_id, UKG_ADAPTER.host_suffixes,
               UKG_ADAPTER.url_patterns),
    _Signature(PAYCOM_ADAPTER.provider_id, PAYCOM_ADAPTER.host_suffixes,
               PAYCOM_ADAPTER.url_patterns),
    _Signature(PAYLOCITY_ADAPTER.provider_id, PAYLOCITY_ADAPTER.host_suffixes,
               PAYLOCITY_ADAPTER.url_patterns),
    _Signature(NEOGOV_ADAPTER.provider_id, NEOGOV_ADAPTER.host_suffixes,
               NEOGOV_ADAPTER.url_patterns),
)

KNOWN_ATS_PROVIDERS = frozenset(signature.provider for signature in _SIGNATURES)

_WEIGHTS = {
    "HOSTNAME": 0.94, "REDIRECT_HOSTNAME": 0.94, "SCRIPT_URL": 0.88,
    "FORM_ACTION": 0.88, "PUBLIC_API": 0.88, "URL_STRUCTURE": 0.60,
    "EMBEDDED_CONFIGURATION": 0.82, "HTML_SIGNATURE": 0.78,
    "STRUCTURED_METADATA": 0.75, "BOARD_LINK": 0.88,
    "NETWORK_ENDPOINT": 0.86,
}
# Public, stable names for the evidence labels a detection can report.
DETECTION_SIGNALS = frozenset(_WEIGHTS)
# URL paths are supporting evidence only. Common `/jobs/<id>` and
# `/recruiting/` routes must not identify an ATS without another signal.
_MIN_CONFIDENCE = 0.72
_CONFIGURATION_ATTRIBUTES = {"data-ats", "data-provider", "data-ats-provider", "data-career-provider"}
_METADATA_KEYS = {"ats", "atsprovider", "provider", "boardprovider", "recruitingplatform"}

# Stable, provider-specific DOM hooks. Match complete id/class tokens rather
# than prose or substrings, which are easy for unrelated pages to contain.
_HTML_SIGNATURE_TOKENS = {
    GREENHOUSE_ADAPTER.provider_id: frozenset(GREENHOUSE_ADAPTER.html_signature_tokens),
    LEVER_ADAPTER.provider_id: frozenset(LEVER_ADAPTER.html_signature_tokens),
    ASHBY_ADAPTER.provider_id: frozenset(ASHBY_ADAPTER.html_signature_tokens),
    SMARTRECRUITERS_ADAPTER.provider_id: frozenset(SMARTRECRUITERS_ADAPTER.html_signature_tokens),
    WORKABLE_ADAPTER.provider_id: frozenset(WORKABLE_ADAPTER.html_signature_tokens),
    WORKDAY_ADAPTER.provider_id: frozenset(WORKDAY_ADAPTER.html_signature_tokens),
    JOBVITE_ADAPTER.provider_id: frozenset(JOBVITE_ADAPTER.html_signature_tokens),
    BAMBOOHR_ADAPTER.provider_id: frozenset(BAMBOOHR_ADAPTER.html_signature_tokens),
    RECRUITEE_ADAPTER.provider_id: frozenset(RECRUITEE_ADAPTER.html_signature_tokens),
    TEAMTAILOR_ADAPTER.provider_id: frozenset(TEAMTAILOR_ADAPTER.html_signature_tokens),
    BREEZY_ADAPTER.provider_id: frozenset(BREEZY_ADAPTER.html_signature_tokens),
    ICIMS_ADAPTER.provider_id: frozenset(ICIMS_ADAPTER.html_signature_tokens),
    ORACLE_TALEO_ADAPTER.provider_id: frozenset(ORACLE_TALEO_ADAPTER.html_signature_tokens),
    SUCCESSFACTORS_ADAPTER.provider_id: frozenset(SUCCESSFACTORS_ADAPTER.html_signature_tokens),
    DAYFORCE_ADAPTER.provider_id: frozenset(DAYFORCE_ADAPTER.html_signature_tokens),
    ADP_RECRUITING_ADAPTER.provider_id: frozenset(ADP_RECRUITING_ADAPTER.html_signature_tokens),
    JAZZHR_ADAPTER.provider_id: frozenset(JAZZHR_ADAPTER.html_signature_tokens),
    APPLICANTPRO_ADAPTER.provider_id: frozenset(APPLICANTPRO_ADAPTER.html_signature_tokens),
    UKG_ADAPTER.provider_id: frozenset(UKG_ADAPTER.html_signature_tokens),
    PAYCOM_ADAPTER.provider_id: frozenset(PAYCOM_ADAPTER.html_signature_tokens),
    PAYLOCITY_ADAPTER.provider_id: frozenset(PAYLOCITY_ADAPTER.html_signature_tokens),
    NEOGOV_ADAPTER.provider_id: frozenset(NEOGOV_ADAPTER.html_signature_tokens),
}
_NETWORK_ENDPOINT_RELS = frozenset({
    "preconnect", "dns-prefetch", "preload", "modulepreload", "prefetch",
})
_NETWORK_ENDPOINT_EMBEDS = (("iframe", "src"), ("object", "data"), ("embed", "src"))


def _host(url: str) -> str:
    try:
        parts = urlsplit(str(url or ""))
        if parts.scheme.casefold() not in {"http", "https"} or not parts.hostname:
            return ""
        if parts.username is not None or parts.password is not None:
            return ""
        _ = parts.port
        return parts.hostname.casefold().rstrip(".")
    except (TypeError, ValueError):
        return ""


def _matching_hosts(host: str, suffix: str) -> bool:
    return host == suffix or host.endswith("." + suffix)


def _vendor_for_host(host: str) -> list[str]:
    return [signature.provider for signature in _SIGNATURES
            if any(_matching_hosts(host, domain) for domain in signature.hosts)]


def _provider_for_config_value(value: object) -> list[str]:
    normalized = re.sub(r"[^a-z0-9]+", "", str(value or "").casefold())
    aliases = {
        GREENHOUSE_ADAPTER.provider_id: set(GREENHOUSE_ADAPTER.configuration_aliases),
        LEVER_ADAPTER.provider_id: set(LEVER_ADAPTER.configuration_aliases),
        ASHBY_ADAPTER.provider_id: set(ASHBY_ADAPTER.configuration_aliases),
        SMARTRECRUITERS_ADAPTER.provider_id: set(SMARTRECRUITERS_ADAPTER.configuration_aliases),
        WORKABLE_ADAPTER.provider_id: set(WORKABLE_ADAPTER.configuration_aliases),
        WORKDAY_ADAPTER.provider_id: set(WORKDAY_ADAPTER.configuration_aliases),
        JOBVITE_ADAPTER.provider_id: set(JOBVITE_ADAPTER.configuration_aliases),
        BAMBOOHR_ADAPTER.provider_id: set(BAMBOOHR_ADAPTER.configuration_aliases),
        RECRUITEE_ADAPTER.provider_id: set(RECRUITEE_ADAPTER.configuration_aliases),
        TEAMTAILOR_ADAPTER.provider_id: set(TEAMTAILOR_ADAPTER.configuration_aliases),
        BREEZY_ADAPTER.provider_id: set(BREEZY_ADAPTER.configuration_aliases),
        ICIMS_ADAPTER.provider_id: set(ICIMS_ADAPTER.configuration_aliases),
        ORACLE_TALEO_ADAPTER.provider_id: set(ORACLE_TALEO_ADAPTER.configuration_aliases),
        SUCCESSFACTORS_ADAPTER.provider_id: set(SUCCESSFACTORS_ADAPTER.configuration_aliases),
        DAYFORCE_ADAPTER.provider_id: set(DAYFORCE_ADAPTER.configuration_aliases),
        ADP_RECRUITING_ADAPTER.provider_id: set(ADP_RECRUITING_ADAPTER.configuration_aliases),
        JAZZHR_ADAPTER.provider_id: set(JAZZHR_ADAPTER.configuration_aliases),
        APPLICANTPRO_ADAPTER.provider_id: set(APPLICANTPRO_ADAPTER.configuration_aliases),
        UKG_ADAPTER.provider_id: set(UKG_ADAPTER.configuration_aliases),
        PAYCOM_ADAPTER.provider_id: set(PAYCOM_ADAPTER.configuration_aliases),
        PAYLOCITY_ADAPTER.provider_id: set(PAYLOCITY_ADAPTER.configuration_aliases),
        NEOGOV_ADAPTER.provider_id: set(NEOGOV_ADAPTER.configuration_aliases),
    }
    return [provider for provider, values in aliases.items() if normalized in values]


def _metadata_provider_values(value):
    found = []
    if isinstance(value, list):
        for item in value:
            found.extend(_metadata_provider_values(item))
    elif isinstance(value, dict):
        for key, item in value.items():
            normalized_key = re.sub(r"[^a-z0-9]+", "", str(key).casefold())
            if normalized_key in _METADATA_KEYS and isinstance(item, str):
                found.extend(_provider_for_config_value(item))
            elif isinstance(item, (dict, list)):
                found.extend(_metadata_provider_values(item))
    return found


def _html_signature_providers(soup: BeautifulSoup) -> set[str]:
    tokens = set()
    for tag in soup.find_all(True):
        for name in ("id", "class"):
            raw = tag.attrs.get(name, ())
            values = raw if isinstance(raw, list) else [raw]
            tokens.update(str(value).casefold() for value in values)
    return {provider for provider, signatures in _HTML_SIGNATURE_TOKENS.items()
            if tokens.intersection(signatures)}


def _network_endpoint_providers(soup: BeautifulSoup, visible_host: str,
                                visible_url: str) -> set[str]:
    """Project already-captured endpoint evidence onto declared provider hosts.

    The only accepted endpoints are the ones the captured page itself declares
    it will contact through resource hints and embedded frames. Endpoints are
    never fetched here, and an endpoint must resolve to a declared provider
    host that differs from the visible page host, so a same-origin path cannot
    impersonate a vendor. Callers cannot inject arbitrary observations here:
    this remains an advisory projection of captured markup, while typed
    verified-fetch endpoint observations are produced only from completed
    authorized responses and consumed through ``project_verified_fetch_advisory``.
    """
    providers: set[str] = set()

    def consider(value: object, *, iframe_src=None) -> None:
        host = _host(str(value or ""))
        if not host or host == visible_host:
            return
        candidates = set(_vendor_for_host(host))
        if iframe_src is not None:
            # Malformed Greenhouse/Lever board-shaped URLs must not create a
            # competing provider candidate. A non-board resource path may still
            # remain advisory evidence; this never grants enrollment authority.
            single_frame = '<iframe src="' + html_escape(str(iframe_src), quote=True) + '"></iframe>'
            for provider, parser in (("greenhouse", greenhouse_board_tenants),
                                     ("lever", lever_board_tenants)):
                if provider not in candidates:
                    continue
                try:
                    parser(visible_url, single_frame, tags=("iframe",))
                except (TypeError, ValueError):
                    candidates.discard(provider)
        providers.update(candidates)

    for link in soup.find_all("link", href=True):
        rel = link.get("rel") or ()
        if isinstance(rel, str):
            rel = rel.split()
        if {str(item).casefold() for item in rel}.intersection(_NETWORK_ENDPOINT_RELS):
            consider(link.get("href"))
    for tag_name, attribute in _NETWORK_ENDPOINT_EMBEDS:
        for tag in soup.find_all(tag_name, attrs={attribute: True}):
            endpoint = tag.get(attribute)
            consider(endpoint, iframe_src=endpoint if tag_name == "iframe" else None)

    return providers


def _exact_tenants(visible_url: str, html: str) -> dict[str, str]:
    """Return native board tenants only when the captured markup proves exactly one.

    This mirrors the enrollment boundary's derivation from exact public board
    URLs. It does not read names, prose or script text, and malformed or
    conflicting markup yields no tenant so enrollment stays review-gated.
    """
    tenants: dict[str, str] = {}
    for provider, parser in (("greenhouse", greenhouse_board_tenants),
                             ("lever", lever_board_tenants)):
        try:
            found = parser(visible_url, html)
        except ValueError:
            continue
        if len(found) == 1:
            tenants[provider] = next(iter(found))
    return tenants


def detect_ats(visible_careers_url: str, html: str = "", *,
               redirect_chain=()) -> ATSDetectionResult:
    """Identify a platform from corroborating URL/page evidence, without fetching."""
    signals: dict[str, set[str]] = {}

    def add(provider: str, signal: str):
        signals.setdefault(provider, set()).add(signal)

    current_host = _host(visible_careers_url)
    current_url = str(visible_careers_url or "")
    for provider in _vendor_for_host(current_host):
        add(provider, "HOSTNAME")

    redirects = tuple(str(url) for url in (redirect_chain or ()) if _host(url))
    for url in redirects:
        host = _host(url)
        for provider in _vendor_for_host(host):
            add(provider, "REDIRECT_HOSTNAME")
        normalized_url = url.casefold()
        for signature in _SIGNATURES:
            if any(re.search(pattern, normalized_url, re.I) for signal, pattern in signature.patterns
                   if signal == "URL_STRUCTURE"):
                add(signature.provider, "URL_STRUCTURE")

    combined = "\n".join((current_url, *redirects)).casefold()
    for signature in _SIGNATURES:
        if any(re.search(pattern, combined, re.I) for signal, pattern in signature.patterns
               if signal == "URL_STRUCTURE"):
            add(signature.provider, "URL_STRUCTURE")

    soup = BeautifulSoup(str(html or "")[:2_000_000], "html.parser")
    for provider in _html_signature_providers(soup):
        add(provider, "HTML_SIGNATURE")
    for provider in _network_endpoint_providers(soup, current_host, current_url):
        add(provider, "NETWORK_ENDPOINT")
    exact_tenants = _exact_tenants(current_url, html)

    for provider, parser in (('greenhouse', greenhouse_board_tenants), ('lever', lever_board_tenants)):
        try:
            if len(parser(current_url, html, tags=('a', 'iframe'))) == 1:
                add(provider, 'BOARD_LINK')
        except ValueError:
            # Invalid evidence for one provider cannot suppress another's link.
            pass
    for tag in soup.find_all("script", src=True):
        src = str(tag.get("src") or "")
        script_providers = _vendor_for_host(_host(src))
        for provider in script_providers:
            add(provider, "SCRIPT_URL")
        for signature in _SIGNATURES:
            # Provider text in an untrusted URL's path, query, userinfo or
            # hostname suffix is not structural provider evidence.
            if signature.provider not in script_providers:
                continue
            for signal, pattern in signature.patterns:
                if signal in {"SCRIPT_URL", "PUBLIC_API"} and re.search(pattern, src, re.I):
                    add(signature.provider, signal)

    for tag in soup.find_all("form", action=True):
        action = str(tag.get("action") or "")
        absolute_action_host = _host(action) or _host(urljoin(current_url, action))
        # The parsed action host is the only strong form-action signal.
        # A vendor API name in another host's path, query or userinfo is
        # attacker-controlled text, not evidence of that provider.
        for provider in _vendor_for_host(absolute_action_host):
            add(provider, "FORM_ACTION")
        for signature in _SIGNATURES:
            for signal, pattern in signature.patterns:
                if signal == "URL_STRUCTURE" and re.search(pattern, action, re.I):
                    add(signature.provider, "URL_STRUCTURE")

    page_text = str(html or "")[:2_000_000]
    for signature in _SIGNATURES:
        for signal, pattern in signature.patterns:
            if signal == "URL_STRUCTURE" and re.search(pattern, combined, re.I):
                add(signature.provider, signal)
    # Vendor names in visible prose are weak, untrusted text. Only inspect
    # structural attributes that commonly carry widget configuration.
    for tag in soup.find_all(True):
        for name, raw in tag.attrs.items():
            if name.casefold() not in _CONFIGURATION_ATTRIBUTES:
                continue
            values = raw if isinstance(raw, list) else [raw]
            for value in values:
                for provider in _provider_for_config_value(value):
                    add(provider, "EMBEDDED_CONFIGURATION")

    for script in soup.find_all("script", attrs={"type": re.compile(r"application/ld\+json", re.I)}):
        try:
            payload = json.loads(script.string or script.get_text())
        except (TypeError, ValueError):
            continue
        for provider in _metadata_provider_values(payload):
            add(provider, "STRUCTURED_METADATA")

    ranked = []
    for provider, evidence in signals.items():
        if not evidence:
            continue
        confidence = 1.0
        for signal in evidence:
            confidence *= 1 - _WEIGHTS.get(signal, 0.72)
        confidence = round(1 - confidence, 2)
        if confidence >= _MIN_CONFIDENCE:
            ranked.append(ATSDetectionCandidate(provider, confidence, tuple(sorted(evidence))))
    ranked.sort(key=lambda item: (-item.confidence, item.provider))
    candidates = tuple(ranked)
    if not candidates:
        return ATSDetectionResult("NO_MATCH", None, 0.0, current_url, (), ())
    # A confident provider must not hide a second, independently detected ATS.
    # Enrollment is provider-specific, so cross-provider disagreement requires
    # review even when one candidate has stronger signals.
    if len(candidates) > 1:
        return ATSDetectionResult("AMBIGUOUS", None, candidates[0].confidence,
                                  current_url, (), candidates)
    best = candidates[0]
    tenant = exact_tenants.get(best.provider)
    return ATSDetectionResult("MATCH", best.provider, best.confidence, current_url,
                              best.evidence, candidates,
                              tenant=tenant,
                              authoritative_enrollment=tenant is not None)
