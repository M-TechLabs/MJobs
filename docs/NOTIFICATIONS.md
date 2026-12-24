# Optional activity notifications

Requirement: **MJ-REQ-204.N02** ([issue 363](https://github.com/MulattoTech/MJobs/issues/363)),
under [MJ-REQ-204](https://github.com/MulattoTech/MJobs/issues/205).

MJobs can send privacy-minimal activity notices to an operator-selected ntfy topic.
This separate worker is **off by default**. Existing in-app notifications and
`MJOBS_NOTIFICATIONS_ENABLED` keep their existing behavior.

## Supported behavior

The server-side provider sends generic text for the latest observed terminal state
of these explicitly profile-owned operations:

| Ownership | Supported operations |
| --- | --- |
| Profile ID is the operation entity | Discovery, document preparation, AI evaluation |
| Owned application ID and matching profile parameter | Application dry-run, application form review, uploaded-resume comparison |
| Owned MOCK application; validated v1 snapshot/profile/fingerprint or exact legacy submit-only request | Fixture application |
| Owned uploaded-resume ID and matching profile parameter | Resume extraction |

States: COMPLETED, FAILED, DEAD_LETTERED, BLOCKED and CANCELLED. Unknown kinds,
unproven ownership, source-wide operations and other profiles are excluded.
For example: “Application dry-run completed. Open MJobs for details.”
A completed operation **does not claim that a real application was submitted**.
No profile name, resume text, employer, job title, document, operation error,
raw parameters or application answers are sent.

Capabilities describe the execution surface as `server`. This provider does not
implement browser desktop notifications, mobile background services, attachments,
email, application submission or a full immutable event stream. The parent lists
other potential events; excellent-match, confirmed-submission, authentication-expiry
and employer-discovery notifications are not implemented by this slice.

The API acknowledgement confirms that the ntfy server accepted the generic
message. It does **not** prove a phone/browser displayed it.

## Discord webhook provider

Discord uses the same opt-in server worker and durable delivery journal. Select
`"provider": "discord"`, set the numeric `webhook_id`, and supply its token
through `token_env` or an absolute private `token_file` path. Do not put the
token into the configuration URL or repository. For example:

```json
{
  "version": 1,
  "enabled": true,
  "provider": "discord",
  "profile_id": "your-existing-profile-id",
  "webhook_id": "12345678901234567",
  "token_env": "MJOBS_DISCORD_WEBHOOK_TOKEN",
  "state_path": "C:/private/mjobs/discord-deliveries.sqlite3",
  "poll_seconds": 10,
  "batch_size": 50,
  "request_timeout": 10
}
```

The provider sends only fixed generic text, disables all mentions, uses the
fixed `discord.com` HTTPS endpoint, disables proxies and redirects, and limits
request time. HTTPX request logs redact the webhook token. Provider construction
revalidates the canonical numeric webhook ID before route construction, so a
directly constructed invalid configuration cannot alter the fixed Discord path;
configuration repr omits destination, credential-reference and private-path
fields, and status, capabilities, validation output and the journal never export
the webhook token or destination. A 429 preserves its
retry delay for explicit operator retry; uncertain delivery is never replayed
automatically. `DELIVERED` requires a complete HTTP 200 Message acknowledgement
matching the configured webhook and exact generic content, with a canonical
nonzero 64-bit message ID and no mentions, attachments or embeds. An empty 204,
partial or mismatched response remains `UNKNOWN`. Server acceptance does not
prove a person saw the message. Attachments, embeds, mention delivery, thread routing,
device receipts, exactly-once delivery, email, and direct application submission
are unsupported. Contract tests use synthetic tokens and a mock transport; they
do not contact Discord.

For a 429 response, the provider keeps the longest supported `Retry-After`,
`X-RateLimit-Reset-After` or JSON `retry_after` delay and rounds fractional seconds
up. Malformed, duplicate, unreadable or out-of-policy hints stop the subscription
through the durable journal instead of substituting a shorter retry. A confirmed
cooldown remains in force if later connection cleanup fails.

For an explicit bounded read-only credential/destination check, run:

```text
python -m cli.notifications --config <private-file> validate
```

This sends one `GET` to Discord's fixed `discord.com` Get Webhook with Token
route, using the configured `request_timeout`, with proxies and redirects
disabled. It does not POST a message, read the application database, or create
or update the delivery journal. Exit `0` means one complete HTTP 200 JSON
response matched the configured incoming webhook ID and type `1`; an empty,
malformed, oversized, mismatched or ambiguous response remains unconfirmed and
exits `1`. Credential, authentication, destination and rate-limit rejections are
sanitized and exit `1`; invalid configuration or a provider without a read-only
validation surface exits `2`. Response metadata is never printed, and the
webhook token is redacted from ordinary HTTPX logs. Channel-follower webhooks,
message readback/edit/delete and webhook metadata mutation remain unsupported.
No live Discord GET was performed for this change because no operator
configuration or token was available; deterministic unit and owned-loopback
wire tests use synthetic credentials and never contact Discord.

Discord's API also exposes a read-only [Get Webhook with Token](https://docs.discord.com/developers/resources/webhook)
metadata operation, separately from Execute Webhook, which publishes a message.
The latest N03 verification record is
[`docs/evidence/2026-12-23-discord-notifications-recheck.json`](evidence/2026-12-23-discord-notifications-recheck.json),
bound to source revision `b048446360c96d814ef571630f9d13938641418a` with a
documentation/evidence-only delta to the branch head. It exercises the read-only
validation surface with deterministic mock and owned-loopback wire transports,
but no selected notification configuration or Discord credential was available
and external provider network calls remained OFF; the live read-only check is
**NOT_RUN** and no external Discord GET or POST was made. The child remains
**PARTIAL** pending credentialed live read-only validation through the command
above. Exact local results and limitations are recorded in that evidence file;
the earlier
[`docs/evidence/2026-12-06-discord-notifications.json`](evidence/2026-12-06-discord-notifications.json)
remains historical.

## Slack incoming-webhook provider

Slack uses the same opt-in worker and durable delivery journal. Select
`"provider": "slack"`, set the `slack_team_id` and `slack_service_id` from the
operator-created webhook URL, and provide its secret token using `token_env`
or an absolute private `token_file` path. The provider constructs only the
standard `hooks.slack.com/services/...` endpoint; GovSlack and arbitrary hosts
are unsupported. Slack binds an incoming webhook to the channel chosen during
setup, and this provider does not override that destination.

```json
{
  "version": 1,
  "enabled": true,
  "provider": "slack",
  "profile_id": "your-existing-profile-id",
  "slack_team_id": "T0123456789",
  "slack_service_id": "B0123456789",
  "token_env": "MJOBS_SLACK_WEBHOOK_TOKEN",
  "state_path": "C:/private/mjobs/slack-deliveries.sqlite3",
  "poll_seconds": 10,
  "batch_size": 50,
  "request_timeout": 10
}
```

Only fixed generic text is sent. The request sets `mrkdwn` to false and omits
`link_names`, disabling formatting and automatic mention parsing. HTTPX request
logs redact the URL token. A valid HTTP 200 `ok` response means Slack accepted
the message; the acknowledgement bytes must be exactly `ok`, without extra
whitespace. It does not prove a person read it. A 429 preserves `Retry-After`
for explicit retry; uncertain sends are never automatically replayed. Slack
documents a general one-message-per-second-per-channel recommendation, but
separate journals/webhooks do not establish a global channel limiter. Blocks,
attachments, threading, channel overrides, message readback/edit/delete, and
exactly-once delivery are unsupported. See Slack's [incoming-webhook
guide](https://api.slack.com/messaging/webhooks) and [rate-limit documentation](https://api.slack.com/docs/rate-limits).

A missing, duplicate or unsupported Slack rate-limit hint stops the subscription
rather than choosing a resumable fallback. Only a connect-phase failure from the
owned default HTTP transport proves that no request bytes were sent. Errors from
an injected transport or after a response begins remain `UNKNOWN`; explicit
retry cannot replay them. Private Slack token files must be bounded ordinary
single-link files, with unchanged identity and metadata across the read. Links
and reparse points are rejected; POSIX files must belong to the current account
and grant no group or other access. Windows account restrictions remain the
operator's responsibility.

The issue's bounded live-validation criterion is **not applicable** to this
outbound-only provider under a no-external-send scope: the webhook method is a
POST that publishes a message, and no read-only validation operation is
available through this interface. No live Slack request was made; local tests
use synthetic credentials and `MockTransport`. This child acceptance candidate
records the criterion as not applicable; it does not claim live delivery,
readback, or parent requirement acceptance. Issue #365 remains open pending
protected integration and issue-owner follow-up.

## SMTP email provider

Email is opt-in through the same server-side worker and durable journal. Select
`"provider": "email"` and configure one SMTP host, sender, exact recipient, and
username. SMTP password comes from either a named environment variable or an
absolute private file path; it is never part of the JSON configuration. The
provider uses implicit TLS with certificate and hostname verification on port
465, and Python's SMTP AUTH login. It does not downgrade to plaintext or
STARTTLS. For example:

The implementation follows Python's [`SMTP_SSL`](https://docs.python.org/3.12/library/smtplib.html#smtplib.SMTP_SSL)
implicit-TLS client and [`ssl.create_default_context`](https://docs.python.org/3.12/library/ssl.html#ssl.create_default_context)
certificate and hostname verification guidance.

```json
{
  "version": 1,
  "enabled": true,
  "provider": "email",
  "profile_id": "your-existing-profile-id",
  "smtp_host": "smtp.example.com",
  "smtp_sender": "mjobs@example.com",
  "smtp_recipient": "operator@example.com",
  "smtp_username": "mjobs@example.com",
  "smtp_password_env": "MJOBS_SMTP_PASSWORD",
  "state_path": "C:/private/mjobs/email-deliveries.sqlite3",
  "poll_seconds": 10,
  "batch_size": 50,
  "request_timeout": 10
}
```

The message is plain text with a fixed subject and generic allowlisted activity
description. Exactly one configured recipient is used; message content cannot
set headers or recipients. One deadline covers TCP connection attempts across
all resolved addresses, the TLS handshake, and the complete SMTP protocol
exchange, including each byte in a multiline reply. TCP connect and TLS
handshake waits poll the remaining budget and cancellation; SMTP writes use
only the remaining budget. Name resolution runs in an owned resolver process
under the same deadline and cancellation checks; numeric addresses bypass DNS.
The shared transport permits up to four resolver children per worker process
and considers at most eight addresses per connection. Candidate addresses share
one connect budget, so a stalled address cannot consume it before alternatives
are tried. On timeout or cancellation, cleanup terminates the owned resolver,
waits up to 0.2 seconds, then escalates to a kill with up to 1 second for reaping
if needed. These cleanup waits can outlast the request deadline. The fixed
local SMTP identity is `mjobs.invalid`, avoiding a local hostname lookup. Cancellation
before message submission is safe; interruption during submission or before
acceptance validation is `UNKNOWN` and is not replayed automatically. The
post-send deadline and cancellation checks still apply before accepting a
successful result. Once the protocol outcome is validated, later connection
cleanup cannot erase acceptance or turn uncertain delivery into a retryable
rejection. Suppressing a send exception cannot establish acceptance. A
successful SMTP response means the server accepted the message,
not that it reached an inbox or was read. SMTP has no read-only receipt query in
this integration, and no live message was sent for validation.

SMTP replies are bounded to 512 bytes per line, 64 lines and 32,768 bytes total.
The parser requires CRLF framing, valid reply separators and one consistent code
through a multiline reply; malformed replies close the connection. These bounds
share the existing deadline and cancellation checks.

Supported capabilities are implicit TLS on port 465, verified server
certificates/hostnames, SMTP AUTH username/password, one exact recipient, and
generic plain-text activity messages. Other ports, plaintext, STARTTLS,
multiple recipients, attachments, HTML, delivery/read receipts, inbox
verification, exactly-once delivery, and arbitrary event streams are
unsupported. Contract tests use an injected synthetic SMTP transport and do not
contact an external mail server.

The current-main verification snapshot for issue [#362](https://github.com/MulattoTech/MJobs/issues/362)
is recorded in [the Email provider evidence](evidence/2026-12-06-email-notifications.json).
It pins the tested source revision, focused unit/integration results, and CLI
capability output. The provider has no browser configuration or delivery UI;
browser acceptance does not apply. No external SMTP message was sent.

## Private configuration

Create a private JSON file outside the repository and outside public/shared
document folders. On Windows, restrict it and its directory to your account.
Use an existing exact MJobs profile ID; there is no cross-profile broadcast.

```json
{
  "version": 1,
  "enabled": true,
  "provider": "ntfy",
  "profile_id": "your-existing-profile-id",
  "server_url": "https://your-ntfy-server.example",
  "topic": "your-private-topic",
  "token_env": "MJOBS_NTFY_TOKEN",
  "state_path": "/data/notifications/deliveries.sqlite3",
  "poll_seconds": 10,
  "batch_size": 50,
  "request_timeout": 10
}
```

For a native Windows runner, use an absolute Windows state path, for example
`C:\\Users\\YourUser\\AppData\\Local\\MJobs\\Notifications\\deliveries.sqlite3`
(with JSON backslashes escaped). For Compose use the container path above.

Use either `token_env` or an absolute `token_file`, never both. Omitting both
supports an operator-controlled topic that requires no authentication. Tokens are
read only when sending and are never written to the delivery journal or output.
A private topic name is not equivalent to authenticated access: configure ntfy
access controls for your destination. There is no default public ntfy topic.

Credential file selectors support local absolute paths. Control characters,
UNC/device paths and Windows alternate streams or reserved names are rejected
before a credential read. Configuration parsing does not open a credential file.

The server URL must be an HTTPS origin with optional port, without credentials,
query, fragment or path. Certificate validation is mandatory. Environment proxies
and redirects are disabled. For an owned local test server only,
`"allow_loopback_http": true` permits a literal loopback address such as
`http://127.0.0.1:18780`; this does not permit plain HTTP to a hostname or LAN address.
Configuration is operator-supplied, never a job payload or public API setting.

No configuration file or `"enabled": false` means no database reads, client creation,
state file or network activity. Reload/restart the worker after changing configuration.

## Run, inspect and recover

Use the normal authorized MJobs runtime environment. The CLI reads
`MJOBS_DATABASE_URL`; it does not migrate or modify the application database.

```text
python -m cli.notifications capabilities
python -m cli.notifications --config <private-file> run --once
python -m cli.notifications --config <private-file> run
python -m cli.notifications --config <private-file> status
python -m cli.notifications --config <private-file> validate
python -m cli.notifications --config <private-file> retry <event-key>
```

`run --once` scans one bounded page and sends at most one notification.
`validate` performs one bounded read-only provider probe where supported (Discord
only); it does not create the journal or require `MJOBS_DATABASE_URL`.
The continuous worker polls at the configured interval. Its durable journal also
spaces send reservations at least one second apart across instances sharing that
file. Scheduling after reservation can bunch actual socket writes; exact network
request spacing is not guaranteed.
MJobs CLI status reports event hashes, attempts and fixed diagnostic codes; its
output omits topic, server URL, tokens, provider response bodies and operation contents.
ntfy publishes JSON to its server root. Discord and Slack use fixed provider
hosts and redact their webhook tokens from ordinary HTTPX request logs.
Separately enabled third-party HTTP tracing can expose destinations or message
bodies; do not enable payload tracing for private destinations.

The first enabled run persists an activation timestamp. Older completed operations
are excluded. Stable-ID sweeps revisit current terminal records without unbounded
queries; repeated observations are deduplicated by operation/kind/state/worker-attempt.
Transitions that begin and end entirely between polls are not reconstructed.

The private SQLite journal atomically reserves each event before sending. It must
remain on persistent storage. Restarting with that journal does not send acknowledged
or unconfirmed events again. Multiple processes using the same journal cannot claim
the same event. Separate journals are separate subscriptions and must not be used
to defeat deduplication.

| Status | Meaning and action |
| --- | --- |
| PENDING | Queued, not sent yet |
| SENDING | A reserved request may be active |
| DELIVERED | Matching ntfy or Discord acknowledgement, exact Slack `200 ok`, or confirmed SMTP acceptance observed |
| REJECTED | Credential/destination problem, explicit provider rejection or rate limit, or failed connection before HTTP request bytes |
| UNKNOWN | Timeout, uncertain transport, invalid/missing acknowledgement, uncertain HTTP result, or interrupted attempt |
| FAILED | Invalid local event; no send |

A stale SENDING attempt is displayed as UNKNOWN. It is never automatically
replayed. A process can fail after the server accepts a message and before the
journal records the acknowledgement; exact-once delivery cannot be guaranteed.
An operator may inspect the destination privately, but this version provides no
force-retry for unknown outcomes.

Only REJECTED outcomes with the documented safe codes can be explicitly queued
with `retry`. A rate-limit response preserves Retry-After and blocks all new
requests to that subscription during the cooldown. The rejected event itself
still requires explicit retry. Each event permits at most three total attempts.
Fix credentials before retrying. A retry command updates the queue; a subsequent
run performs the request. No failed event is retried in a background loop.

The journal binds the profile, provider and destination. Changing the topic or
server while reusing it fails closed; rotating a credential is permitted.
Do not delete or alter the journal to force another send. Back it up while the
worker is stopped, alongside its private configuration, and restore both together.
The existing application database backup does not include this separate volume.

For embedded use and synthetic testing, Email transport injection is explicit:
pass `smtp_factory` and, when needed, `cancellation_event`. Passing the HTTP
`transport` argument for Email is rejected before selecting a default SMTP
constructor. An explicitly supplied factory is preserved even if it evaluates
as false. Constructing a provider does not send; disabled configuration creates
no provider.

## Optional Compose service

After the source is integrated and the ordinary guarded release is qualified,
place `config.json` (and optional token file) in a private host directory.
For a token file, use `/run/mjobs-notifications/ntfy.token` inside the configuration.
Set `MJOBS_NOTIFICATION_CONFIG_DIR` to that existing directory. Set
`MJOBS_NTFY_TOKEN` only if using `token_env`.

```text
docker compose -f compose.yml -f compose.notifications.yml --profile notifications up -d notification-worker
docker compose -f compose.yml -f compose.notifications.yml --profile notifications exec notification-worker python -m cli.notifications status
docker compose -f compose.yml -f compose.notifications.yml --profile notifications stop notification-worker
```

The optional overlay uses the existing image, private database connection file
and egress network. It mounts no document or credential database volume.
Its notification journal has a separate persistent `notification-state` volume.
Loading the overlay does not enable external application submission. Existing
production migration/release guards still apply.

## Validation and provider references

Deterministic tests:

```text
python -m pytest -q tests/unit/test_notification_configuration.py tests/unit/test_ntfy_provider.py tests/integration/test_notification_delivery.py
```

A separate opt-in smoke test requires an **owned, unauthenticated local ntfy
server**. Set `MJOBS_ENABLE_NTFY_LIVE=1` and
`MJOBS_NTFY_LIVE_URL=http://127.0.0.1:<owned-port>`, then run
`tests/integration/test_ntfy_live.py`. It refuses non-loopback destinations,
uses a random synthetic topic, publishes one generic synthetic outcome through
the ordinary runner/provider, polls cached messages and verifies restart dedupe.
It never calls a public notification topic or enables production configuration.

Official contract: [publishing](https://docs.ntfy.sh/publish/),
[authentication and access control](https://docs.ntfy.sh/config/),
[message polling](https://docs.ntfy.sh/subscribe/api/).
ntfy sequence IDs update client notifications but append server messages; this
implementation does not treat them as idempotency keys.

Last executed checks and exact source revisions belong in
`docs/evidence/2026-11-13-ntfy-delivery.json`. Code presence, a skipped local smoke,
or a passing fixture is not provider runtime evidence or formal acceptance.
