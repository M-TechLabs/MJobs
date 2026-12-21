> **Current workflow policy:** The required merge status is the hosted CI / required check (ruleset switched 2026-12-18; the organization-owned repository has an active ALLGREEN merge queue; MJobs / local change validation is retired as a gate; see `docs/PR_PUBLICATION_POLICY.md`). Paid hosted AI review is unavailable; DeepSeek Flash High is the accepted independent reviewer. Older hosted-review/CI gates and expired deadlines below are historical where they conflict with this policy. Missing or failed hosted checks are never PASS. Do not buy credits, raise spending limits, or enable paid automation.

# Requirement / Issue Catalogue Policy

The source prompt contains **301 numbered requirements (0–300)**. All are preserved as stable IDs
`MJ-REQ-000` … `MJ-REQ-300`.

The catalogue also contains **65 independently shippable child issues** for provider-specific
integrations that would otherwise be buried inside broad parent requirements.

Total issue seed entries: **366**.

Examples/enum values are acceptance details, not separate features. Independently deployable adapters/providers
are split. If implementation reveals another independently shippable capability, create a child issue under the
source requirement and add traceability before coding it.
