# Telegram Delivery — architecture and operations

## Ownership and interfaces

This repository owns the Telegram process, bot API client, encrypted bot token
storage, chat discovery, named destinations and delivery records. Gateway Core owns OAuth, source configuration, public tool
contracts and grants. Manager owns the browser PIN/session/CSRF and proxies
the private Telegram administration API. Task Queue can send Telegram
messages through the registered MCP tools; it does not read Telegram SQLite.

- MCP endpoint: `http://telegram-delivery:8781/mcp/` (private only).
- Management: `/internal/*`, `Authorization: Bearer
  <TELEGRAM_ADMIN_TOKEN>` with a 32+ character secret.
- Liveness: `/health`; no public host ports.
- Persistent state: `TELEGRAM_DB_PATH` (normally
  `/data/telegram.sqlite3`).
- Encryption: `TELEGRAM_ENCRYPTION_KEY`, a stable Fernet key. Do not rotate
  it without explicitly re-encrypting stored bot credentials.

Generate a fresh Fernet key for **new** installations only:
`python3 -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'`
(with `cryptography` installed). Production must preserve its existing key.

## Runtime behavior

The HTTP MCP exports `list_destinations`, `telegram_send`,
`telegram_inbox_read`, `telegram_inbox_ack` and `telegram_send_interactive`.
The managed source grants and stable names are stored in Gateway.

The single receiver polls Telegram getUpdates for discovery when no conflicting
webhook exists. Long polling requests wait up to 30 seconds server-side
(45-second HTTP socket timeout); all other Bot API calls keep their 15-second
HTTP timeout. The next sequential polling round starts immediately after a
successful round, including empty batches. A fixed five-second backoff is
applied after an unsuccessful round (error, receiver/webhook conflict, full
inbox), a closed gate or no enabled bots. getWebhookInfo is checked on first
poll per bot, again after HTTP 409, and after an observed disable/re-enable
or gate close/reopen. Conflicting webhooks are never removed automatically.
An in-flight poll may finish after the gate closes; the gate is checked
before each subsequent bot poll. Multiple bots are still polled sequentially:
an idle bot can delay the next bot by the long poll duration; a failing bot
can cause round-level backoff. No concurrency or lock architecture changes.

Callback timing is logged at INFO via the existing Uvicorn error logger
hierarchy (uvicorn.error.telegram.receiver). Durations are monotonic
milliseconds: lock_wait_ms, durable_ms (transaction including commit),
total_ms (callback processing after receipt, including ACK and editing),
ack_ms and edit_ms (including any keyboard-only fallback). Logs include only
fixed outcome/attempt indicators and durations, not tokens, IDs, message
content, context or remote error descriptions. These are server-side timings;
Telegram does not provide a click timestamp. The spinner ACK and edits
remain strictly after durable acceptance; no retry or business semantics
change.

The receiver records chat identity and presence, plus ordinary text only
for inbound-enabled private destinations, bound to the current bot/chat/user
and destination binding. Core grants authorize agent access; scope IDs remain
internal authorization generations. Inbox insertion and offset
advancement share a SQLite transaction. See [Inbound inbox](docs/inbound-inbox.md)
for independently grantable MCP read/ack tools, optional global filters,
explicit cross-destination ACK, backpressure and private
administration. Management supports discovered-chat review, ignoring, approving,
destination impact reports, guarded rebind/delete, Inbound and bot toggles.

`telegram_send` accepts an optional idempotency key. Delivery outcomes can
be accepted, failed, unknown or partial; a timeout after a Telegram API
request can mean the message was delivered. An unknown outcome must not
trigger a blind resend. Keys are scoped to destination bindings to avoid
reuse across a rebind.

## Formatting

`telegram_send` accepts optional
`parse_mode="HTML"` (omitted means backwards-compatible plain text).
Formatting is included in delivery idempotency.
Long HTML sends split at visible text boundaries with balanced tags;
malformed HTML is rejected before the first API call. Telegram can still
reject unsupported attributes or invalid links; errors are reported rather
than blindly retried. HTML-escape untrusted text at the source.

## Managed deployment

Use the schema-v2 Switchboard installer to update the selected add-on. Keep the
SQLite state, stable Fernet key, private network and discovery gate. Never run
two receivers for the same bot. Use a disposable staging database for tests.
Retired summary metadata is preserved and archived on destination rebind/delete;
there are no summary tools or maintenance endpoints.

## Testing

Run `bash scripts/test.sh`. It builds an isolated image and runs
`tests/test_*.py` with network disabled and no mounted production state.
This validates outbound, management and regression behavior without live
Telegram access.


## Read-only database migration preflight

From the **Telegram repository checkout on the Docker host**, with the existing
key supplied through the private environment (never print or paste the key):

```bash
# Run with permission to read the existing SQLite and its WAL:
python3 scripts/preflight_sqlite.py \
  --db /path/to/managed/telegram.sqlite3
```

This reads the specified database with SQLite `mode=ro`, creates an online
consistent snapshot in a private temporary directory, then runs the current
`Store.initialize()` migration **only on that snapshot**. It verifies SQLite
integrity, decrypts every bot token (without printing it), and checks that
protected historical records and row counts survive. The temporary copy is
deleted at exit. It does not contact Telegram, send a message, start Docker
services or change the production DB.

The preflight intentionally does **not** prove Docker image parity,
network/DNS compatibility, Manager proxy routing or the live container's
mounts/UID. Confirm those separately before a targeted deployment. Do not
display environment variables containing encryption keys or service tokens.

## Interactive delivery (T2)

The same receiver handles inline-button callbacks. See [T2 interactive messages](docs/interactive-messages.md) for the send contract, binding and scope validation, callback identity, expiry, response cardinality and inbox filtering. Telegram callback acknowledgment is separate from MCP ACK.
