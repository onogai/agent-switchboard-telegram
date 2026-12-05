# Switchboard Telegram Delivery

Independent Telegram add-on with its own SQLite state, encrypted bot tokens,
bot/chat discovery, named destinations, private management API and HTTP MCP.
No Gateway or Queue Python package is required.

## Endpoints and security

- Private MCP: `http://telegram-delivery:8781/mcp/`
- Private management API: `/internal/*`, authenticated by
  `TELEGRAM_ADMIN_TOKEN`
- Health: `/health`
- SQLite: `TELEGRAM_DB_PATH` (default `/data/telegram.sqlite3`)
- Bot token encryption: `TELEGRAM_ENCRYPTION_KEY` (stable Fernet key)

MCP tools: `list_destinations`, `telegram_send`.
Optional inbound: `telegram_inbox_read` and `telegram_inbox_ack`.
Read supports independent optional destination, event_type and context filters;
without filters it returns all pending events across active inbound destinations.
Text-only consumers must explicitly pass event_type="text". ACK accepts explicit
event IDs across active destinations when destination is omitted.
Enable Inbound on a private destination in the Manager panel. Agents use
optional destination slugs for read/ACK; Core tool grants are the only agent authorization.
Groups and channels remain outbound-only. See [Inbound inbox operations](docs/inbound-inbox.md)
for migration, lifecycle, consumer semantics and T3 acceptance.

Interactive delivery: `telegram_send_interactive` sends one message with
inline buttons to an inbound-enabled private destination, with expiry and response policy.
Optional native button styles and row layout control appearance. After durable
acceptance the addon attempts to remove the buttons and append a response footer.
The responder is derived internally; T1/T2 scope_id and sender_ids parameters
are intentionally removed from the public contracts in T3.
Responses use the same inbox with exact event-type/context filters.
See [T2 interactive messages](docs/interactive-messages.md).

Modern Gateway uses the `telegramhub` Registry source; its public names,
OAuth, approvals and grants remain Core responsibilities.

## Formatted messages

`telegram_send` accepts optional
`parse_mode="HTML"`. When omitted, content stays literal plain text.
Use Telegram Bot API HTML markup: `<b>bold</b>`, `<i>italic</i>`,
`<a href="https://example.com">links</a>`, and `<code>code</code>`.
Escape external text with HTML entities (`&amp;`, `&lt;`).

Formatted sends split long messages at visible-text boundaries while
closing and reopening tags. Interactive messages must fit a single 4096-unit message.
Invalid markup and unsupported modes fail before delivery. Telegram may
reject unsupported attributes or invalid links.

## Functionality

- Store bot credentials encrypted; enable/disable bots and discover chats
  through polling (a webhook may block polling).
- Approve chats, map them to destinations and manage rebindings.
- Idempotent outbound sends and uncertain-outcome diagnostics; never
  blindly retry a potentially accepted Telegram API send.
- Manage bot/destination/delivery metadata from the private Manager proxy.

## Deployment

Install and update through the Switchboard schema-v2 installer. The managed
`compose.addon.yaml` uses file-mounted credentials and a persistent SQLite state
owned by the add-on. Preserve the existing Fernet key when updating. The
managed receiver requires the `state/database/discovery.enabled` gate file.
Staging `compose.yaml` uses a disposable `./state` directory and is not production.

The legacy default-destination send and pinned-summary tools are retired.
Existing summary metadata is retained for historical compatibility; destination
rebind/delete archives old records without editing or unpinning Telegram messages.

Run `bash scripts/test.sh` for disposable Docker tests and Compose
validation. Never expose MCP or the private management API to the
public Internet or start simultaneous Telegram receivers for one bot.
