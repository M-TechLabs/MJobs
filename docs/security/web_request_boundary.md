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

The configured public host is treated as its HTTPS origin regardless of the
plain-HTTP backend scheme Cloudflare Tunnel uses. For a matching public Host,
the middleware normalizes the request scheme to HTTPS before routing so
generated absolute redirects (for example trailing-slash and static-directory
redirects) keep `https://` and cannot downgrade to `http://`. Untrusted
`Forwarded`/`X-Forwarded-*` headers do not influence host, origin or scheme
decisions. Public-host responses include
`Strict-Transport-Security: max-age=31536000; includeSubDomains`, including
middleware denials and the unhandled-error response; direct local-host
responses do not emit HSTS. The API and web sources neither issue `Set-Cookie`
nor read `document.cookie`; session cookie attributes belong to the Cloudflare
Access edge cookie. Spoofed `CF-Access-*`, proxy identity, forwarded or cookie
headers never authenticate or authorize a public-host request in the
application. The internal `testserver` hostname is accepted only when no public
host is configured; production public-host mode allows only the configured
public host and the documented local hosts.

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

## Deployed-host checks still required (read-only)

The offline suite proves the application-side controls above, but it cannot
contact the deployed host or read the owner's Cloudflare account. The following
checks are NOT_RUN and must be collected read-only by the owner or an authorized
verifier; they do not authorize changing policy, DNS, tunnel or host settings.

| Evidence needed | Read-only check and expected observation | Access the owner must provide |
| --- | --- | --- |
| Edge HTTPS and HTTP→HTTPS behavior | From outside, probe `http://mjobs.m-techlabs.com/` and confirm an unambiguous redirect to `https://` or refusal; probe `https://mjobs.m-techlabs.com/` and confirm a valid TLS certificate and an anonymous Access login redirect/denial with no application data. | Permission to run unauthenticated read-only HTTP probes against the public hostname, and Cloudflare zone/SSL/TLS read access (or owner-run output) confirming the Always Use HTTPS/redirect rule and TLS mode. |
| Deployed headers, redirects and revision | After a separately authorized deployment of the tested revision, read response headers for public `/health`, `/__deployment` and an authenticated redirect from a route known to emit one: confirm `Strict-Transport-Security`, CSP, no-store, nosniff, no-referrer, no API `Set-Cookie`, HTTPS `Location`, and `/__deployment` commit equal to the exact deployment revision. | An authorized deployment record/revision and outside read-only probe permission; an authenticated owner session for the redirect check. |
| Cloudflare Access app and complete policy list | Read the self-hosted Access application for `mjobs.m-techlabs.com`: exact hostname, identity providers, default 12h session and 1h external-evaluation override, HttpOnly setting, SameSite setting, OPTIONS preflight bypass disabled; enumerate every policy, including the owner-email selector and external-evaluation allow policy, and confirm no Bypass/everyone/IP-wide policy. Confirm the external evaluator endpoint is HTTPS and what decision population it authorizes. | Read-only Cloudflare API token with Zero Trust Access Apps & Policies read (plus Tunnel/Account/DNS read as needed), or owner-provided sanitized dashboard exports/screenshots; no policy mutation. |
| Tunnel ingress and Access JWT enforcement | Read the tunnel ingress for `mjobs.m-techlabs.com` → `http://api:8000`: confirm the exact hostname match, Access JWT audience enforcement, no path or alternate-host bypass, and tunnel health. | Read-only Zero Trust Tunnel access or a sanitized owner export of ingress configuration (excluding tunnel token/secrets) and tunnel status. |
| Session cookie `Secure`, `HttpOnly`, `SameSite` | In an interactive browser login, inspect raw `Set-Cookie` for `CF_Authorization` (and any Access cookie) in sanitized DevTools/HAR output: verify `Secure`, `HttpOnly`, the configured `SameSite` value, `Path=/`, and expiry/max-age matching the session policy; verify `document.cookie` does not expose the session token; verify app API/static/denial/error responses still carry no `Set-Cookie`. Never commit cookie values or credentials. | Owner completes the login or authorizes a dedicated test session/account; no cookie or credential values enter the repository or evidence. |
| Remote sign-in allow/deny and authorization | Anonymous `/`, `/profiles` and `/openapi.json` are denied or redirected to Access login without private data. The owner identity completes sign-in and loads the workspace; a non-approved identity is denied. If the external-evaluation allow policy remains configured, test both an approved and a non-approved evaluator identity. Confirm invalid/expired sessions or tampered Access JWTs are rejected at the edge and that the allowed identity's PERSONAL workspace access scope (all profiles, no per-profile isolation) is accepted. | Cloudflare Access audit-log read or owner-run login results; at least one permitted and one denied test identity, plus an approved evaluator identity if that policy applies; owner authorization to attempt sign-in; sanitized results only. |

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
- `tests/integration/test_web_security_remote_boundary_173.py` covers the
  reopened offline boundary: plain-HTTP backend requests behind the public
  host keep HTTPS expected origins and HTTPS redirect `Location` values,
  public-host HSTS on allowed, denied and unhandled-error responses, ignored
  spoofed Access/proxy/cookie/path-rewrite headers, exact public-exemption
  boundaries on remote private paths, no API/web session cookie surface, and
  the absence of cookie-writing and `document.cookie` access in production
  sources.

Run-specific source, review, failure and deployment receipts belong in the
containing PR and dated evidence, not in this general contract.
