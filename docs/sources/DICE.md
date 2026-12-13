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

Offline tests use synthetic data and `httpx.MockTransport`; they make no provider requests. One bounded, read-only request to the [official Dice MCP service](https://www.dice.com/career-advice/how-to-connect-the-dice-mcp-server-to-your-ai-assistant) returned ten canonical Dice job links on December 13, 2026 UTC. The run used the MCP transport at revision `4190424bb73338120c209c7bd145904548d17197`, blob `4c2443c80346add4de07611aba05ab882f8f440d`, also used by protected PR #1264 and this declaration. The sanitized count-only receipt SHA-256 is `B6D69754FF6BDC9706432BFC5E1D37EF666D9BAA787C28212713AB38BFC8A7D5`. The run used no credentials and retained zero provider result rows. This evidence covers one manual preview search.
