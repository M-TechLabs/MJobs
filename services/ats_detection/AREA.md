# ATS Detection Area

Owns provider identification from public career-page evidence. Detection does
not imply job enumeration, authentication, or application automation support.

## Boundaries
- Consume only page content and redirect metadata fetched by a bounded,
  same-origin approved discovery transport.
- Return confidence and evidence categories; ties and weak evidence require
  review rather than a provider guess.
- Treat HTML, script URLs, forms, and embedded configuration as untrusted data.
- Provider detection is independent from `services/discovery/sources`, which
  owns job collection adapters.
- Do not submit forms, execute page scripts, or bypass access restrictions.

## Current slice
MJ-PR-018 adds deterministic evidence signatures for common ATS families and
custom-domain attribution. Search is disabled by default and accepts injected
provider adapters; no external search service is configured in this slice.

MJ-REQ-064 adds structural HTML signature tokens for every declared provider
family and an advisory endpoint projection from already-captured page markup:
resource hints and embedded frames only. No endpoint is fetched and no
arbitrary observation input is accepted. True network-observed public
endpoints have no trusted already-captured producer or same-company consented
scope yet, so that literal dimension remains held and issue #65 stays open.

Results separate advisory evidence from authoritative enrollment. `tenant` is
populated only when captured markup proves exactly one native board tenant, and
`authoritative_enrollment` is true only then; tenantless or conflicting
endpoint/signature evidence stays advisory and cannot authorize enrollment.
Evidence keeps deterministic precedence, vendor-host scope binding, explicit
ambiguity/refusal, and detection-only `support_status="UNSUPPORTED"`; it never
enables application support or bypasses exact tenant/consent gates.
