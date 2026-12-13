# Dice manual preview

Requirement: `MJ-REQ-302` · Provider ID: `dice`

Dice is available only through the explicit, user-triggered source preview. The preview uses the existing bounded Dice MCP client and returns a temporary list of jobs; it does not enroll Dice, schedule collection, or persist results. Dice is deliberately absent from the default collector registry.

## Declared capabilities

| Capability | Support |
| --- | --- |
| Collection strategy | Manual only; explicit preview request |
| Discovery | Supported for the bounded preview result |
| Job detail fetch | Unsupported |
| Salary | Unsupported |
| Remote metadata | Unsupported |
| Application redirect or submission | Unsupported |
| Application status | Unsupported |
| Enrollment, scheduled collection, durable ingestion | Unsupported |

The typed source declaration in `services.discovery.sources.dice.capabilities()` marks only `DISCOVERY` as supported and uses `MANUAL` strategy. Preview is an API action, not a collector registry entry or a persistent collection capability.

## API and transport

`POST /profiles/{profile_id}/source-previews/dice` is an explicit preview operation. It retains its existing request and response shapes, personal-mode gate, profile existence check, sanitized errors, and non-persistence behavior. The API imports its provider operation from `services.discovery.sources.dice`; that module delegates to the existing `services.discovery.dice_preview` MCP client, so transport, bounds, parsing, URL validation, and error handling remain in one place.

Requests use only the keyword and optional location supplied for the preview. Profile contents are not sent to Dice. The endpoint does not configure a source, trigger the default collector, schedule work, or save results.

## Verification boundaries

Offline tests use synthetic data and `httpx.MockTransport`; they make no provider requests. The live Dice count-only probe is intentionally not run here; the coordinator may cite its separately captured result. Local test results do not establish live availability, provider terms, enrollment, persistent collection, hosted validation, or formal acceptance.
