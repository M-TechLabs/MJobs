# Web request boundary

MJobs combines an owner-controlled local API with the existing Cloudflare Access
deployment. The request-origin checks are a browser defense; they do not
authenticate a caller or establish permissions.

## Request handling

The API rejects duplicate Host, Origin, Referer or Sec-Fetch-Site headers with a
fixed 400 response before dispatch. A proxy and application must not authorize
different values from an ambiguous header list.

An explicit Origin must match the expected origin. When Origin is absent, an
explicit Referer is parsed and its scheme, hostname and effective port must
match. Paths and queries are not used as authorization evidence. Relative URLs,
userinfo, malformed ports, controls, whitespace, backslashes and fragments are
rejected. Default HTTP/HTTPS ports normalize to 80/443. Prefix and sibling-host
matches are never sufficient.

Explicit cross-site, same-site or invalid Sec-Fetch-Site values still deny
private reads and mutations. A favorable referrer or fetch signal cannot
override an explicit Origin denial. Public shell/assets and health reads remain
available under the existing policy; this does not exempt mutations.

For the explicitly configured public hostname, private reads as well as
mutations require affirmative same-origin context. The accepted evidence is an
exact matching Origin, a valid Referer whose origin matches, or
Sec-Fetch-Site: same-origin. An explicit foreign Origin or non-same-origin
fetch-site value is denied and cannot be overridden by another favorable
header. Public shell, asset and health/readiness paths retain their existing
read exemptions; they do not make private API reads public. Cloudflare
terminates HTTPS, so the expected public origin is always HTTPS.

Clients using the public hostname without supported same-origin context are
denied access to private reads and mutations. Origin, Referer and Fetch
Metadata are request-provenance signals, not credentials: they do not
authenticate a caller or establish authorization. Remote authentication,
authorization and session policy remain the responsibility of the existing
Cloudflare Access boundary. Existing headerless clients addressing a local
hostname keep their API contract; this local compatibility behavior is not a
multiuser authentication boundary.

Rejected requests keep no-store, nosniff, no-referrer and the existing restrictive
Content-Security-Policy. Their responses do not echo header values or private
records.

## Validation error response privacy

Generic FastAPI 422 validation responses preserve a compact `detail` array
with coarse location structure, nonnegative list indexes and fixed error
categories. A dictionary key may itself contain an application answer or
credential; custom validator messages and error-type strings can also contain
rejected content. None is treated as safe response text. String location
components are redacted to `[field]`; up to 32 errors and six location
components per error are returned. Route-specific credential and AI-settings
errors continue to use their fixed error codes.

Clients must not rely on raw nested field names or free-form validator messages
in 422 responses. This guard applies to the common RequestValidationError
handler; it does not make arbitrary route-specific HTTPException detail or
ValueError text safe. Those remain separate review surfaces.

The browser job extraction and cheap prefilter preview routes also use fixed
messages for their handled service/validation failures. Their existing status
codes, machine-readable codes and `detail` shape are preserved, but exception
text is never included. Captured content, persisted search criteria and provider
diagnostics must not become response diagnostics. These guards do not add retry,
persistence or external requests. Synthetic fault-injection tests cover both
error classifications, bounded output, unchanged stored records and recovery.

## Security boundaries and limitations

Local clients with no browser-origin headers remain trusted by the existing
local API contract. Consequently this change does not prove protection against a
legacy browser or intermediary that supplies none of these headers. Local
machine access is not a multiuser authentication boundary.

Remote authentication, authorization, HTTPS and session-cookie attributes remain
the deployment's Cloudflare Access/tunnel responsibilities. An observed allow
policy, secure cookie flag or successful owner session alone does not establish
every policy's authorization behavior. The original MJ-REQ-172 requirement stays
incomplete until all its criteria have evidence.

The referrer fallback follows the origin-verification guidance in the
[OWASP CSRF Prevention Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html#using-standard-headers-to-verify-origin).
The local headerless-client exception above is an explicit compatibility
boundary; public-host private API clients must carry supported same-origin
context.

## Verification

- Unit request-boundary tests cover malformed/foreign referrers, duplicate
  headers in both orders, explicit denial precedence, public private-read and
  mutation admission, denied public requests without same-origin context,
  public health reads and preserved local headerless-client behavior.
- Persisted API tests prove rejected requests leave saved searches unchanged
  after closing and reopening the database.
- A controlled Chromium test preserves the real browser Referer while a
  test-only ASGI proxy strips Origin and fetch metadata. It asserts both the
  original browser metadata and the exact headers reaching the application.
  This is an injected proxy condition, not a claim that current Chromium
  naturally omits those headers.
- Existing private-read, error-header, CSP and structured-job-text regressions
  remain separate checks.
- `tests/integration/test_web_security_sustain_173.py` exercises the real
  application factory: Host allow-listing against DNS rebinding (an unlisted
  Host is rejected even when Origin and Sec-Fetch-Site agree with it), public
  shell/asset/health exemptions that cannot be reused through traversal-shaped
  raw paths, the generated API schema staying a private read on the public
  host, no `Set-Cookie` from the API on reads, mutations or denials (session
  cookies belong to Cloudflare Access), the CSP directive set, and a static
  guard that production web sources contain no raw-HTML or code-execution sink.

Run-specific source, review, failure and deployment receipts belong in the
containing PR and dated evidence, not in this general contract.
