# Notification providers

Owns the opt-in server-side notification worker, strict private provider
configuration, generic profile-owned terminal-operation event selection, the
durable SQLite delivery journal, and ntfy, Discord, Slack and SMTP email
provider adapters.

Requirements: MJ-REQ-204, MJ-REQ-204.N01, MJ-REQ-204.N02, MJ-REQ-204.N03,
MJ-REQ-204.N04, MJ-REQ-204.N05.

## Public interfaces

- `services.notifications.configuration`: `NotificationConfig`, `parse_config`,
  `load_config`, `read_token` and `read_smtp_password`.
- `services.notifications.providers`: `create_provider`,
  `capability_descriptors` and `validate_provider`.
- `services.notifications.providers.discord`: `DiscordProvider`, including the
  bounded read-only Get Webhook with Token `validate` operation.
- `services.notifications.journal`: `DeliveryJournal` durable reservations and
  sanitized status.
- `services.notifications.runner`: bounded `run_once` delivery scan.
- `cli.notifications`: `capabilities`, `run`, `status`, `retry`, `health` and
  `validate` commands.
- `services.notifications.contract`: provider-neutral event, result,
  validation and capability dataclasses.

## Safety boundaries

- Delivery stays disabled by default and only starts from explicit operator
  configuration; disabled configuration constructs no provider, reads no
  credential, creates no journal and makes no network request.
- Credentials come only from a named environment variable or a bounded private
  file through existing secret handling. Tokens, destinations, credential
  references and private state paths stay out of configuration repr, CLI
  output, HTTPX logs and the delivery journal.
- The Discord adapter uses only the fixed `discord.com` HTTPS route, revalidates
  the canonical numeric webhook ID before route construction, disables
  redirects, proxies and mentions, bounds requests and acknowledgements, and
  never logs or exports the webhook token. Only the explicit CLI `validate`
  command performs the read-only GET; uncertain sends are never automatically
  replayed.
- Provider capabilities are declared exactly. Unsupported surfaces fail closed
  and no provider bypasses anti-bot, access-control, consent or application
  submission boundaries.

## Tests

- Configuration, credential, disabled-default and provider contract tests:
  `tests/unit/test_notification_*.py`, `tests/unit/test_discord*.py`,
  `tests/unit/test_slack*.py`, `tests/unit/test_email*.py`,
  `tests/unit/test_ntfy_provider.py` and
  `tests/unit/test_webhook_private_http.py`.
- Durable delivery, provider wire and recovery integration tests:
  `tests/integration/test_notification_*.py`, `tests/integration/test_discord*.py`,
  `tests/integration/test_slack*.py`, `tests/integration/test_email*.py` and
  `tests/integration/test_ntfy_live.py`. Discord tests use synthetic credentials
  with mock or owned-loopback transports and never contact Discord.

Do not add real recipient delivery, cross-profile broadcasts, public API
provider selection, automatic replay of uncertain delivery, secret logging,
credential leakage or external application submission to this area.
