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
arbitrary observation input is accepted. Network-visible public endpoint
evidence is produced only as a minimal typed advisory from completed
authorized same-origin public feed responses in Verify, ordinary refresh and
flywheel discovery; markup-only custom-domain detections and unobserved
endpoints remain held, so issue #65 stays open.

Results separate advisory evidence from authoritative enrollment. `tenant` is
populated only when captured markup proves exactly one native board tenant, and
`authoritative_enrollment` is true only then; tenantless or conflicting
endpoint/signature evidence stays advisory and cannot authorize enrollment.
Evidence keeps deterministic precedence, vendor-host scope binding, explicit
ambiguity/refusal, and detection-only `support_status="UNSUPPORTED"`; it never
enables application support or bypasses exact tenant/consent gates.

## Endpoint observation tamper model
Dynamic endpoint observation readback (MJ-REQ-064) is an application-level
consistency check for accidental corruption or for edits made without direct
database write access. It recomputes the canonical SHA-256 receipt digest and
requires the operation-owned append-only `COMPANY_SOURCE_ENDPOINT_BOUND` audit
link with exact operation, source, company and profile bindings.

An attacker with direct database write access who can forge or delete the
receipt, the binding audit row and other operation/source rows is explicitly
out of scope by the accepted project threat model. The deterministic digest is
an integrity/consistency binding, not a secret-key MAC; no secret key is used,
and no cryptographic non-repudiation or database-write tamper resistance is
claimed.
