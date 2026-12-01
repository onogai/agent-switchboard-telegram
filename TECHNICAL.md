# Telegram Delivery — architecture and operations

## Ownership and interfaces

This repository owns the Telegram process, bot API client, encrypted bot token
storage, chat discovery, named destinations, delivery records and summary
management. Gateway Core owns OAuth, source configuration, public tool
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

## Managed add-on migration path

The repo also ships an isolated schema-v2 Compose/manifest and a guarded offline
`scripts/adopt_existing.py` importer. It preserves the real legacy bot-token
encryption key, Admin token, stored IDs, idempotency records and summaries.
The new managed instance has no discovery polling until its
`state/database/discovery.enabled` gate file exists. The old and new SQLite
databases must never run as concurrent delivery owners. Manager's existing
legacy URL must be repointed at `http://addon-telegramhub:8781` at cutover;
the Switchboard Core production Compose now supports the
`SWITCHBOARD_TELEGRAM_SERVICE_URL` override.

For the exact staged install, freeze, backup, import, cutover, Manager routing,
verification and rollback procedure see [MIGRATION.md](MIGRATION.md).
**Repository support does not imply that production has been migrated.**

## Runtime behavior

The HTTP MCP exports `list_destinations`, `telegram_send`,
`telegram_upsert_summary`, `telegram_inbox_read`, `telegram_inbox_ack`,
`telegram_send_interactive` and `send_telegram`. The last tool is a
compatibility shim using `TELEGRAM_DEFAULT_DESTINATION` and should not be
mistaken for the removed legacy Gateway source. The modern production
source is `telegramhub`; grants and stable names are stored in Gateway.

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

`telegram_upsert_summary` stores one message per destination/key,
updates its content and can pin it. Content persistence and pin result are
separate: a pin rejection can return `status: partial` while
`content_saved: true`. Do **not** resend or regenerate the summary in that
case. Manager exposes `/internal/summary/status`,
`/internal/summary/permissions` and `/internal/summary/pin` for
diagnosing rights and retrying **pin only**. The API requests require the
private service token; Manager also enforces its own browser CSRF/session.

## Formatting

Modern `telegram_send` and `telegram_upsert_summary` tools accept optional
`parse_mode="HTML"` (omitted means backwards-compatible plain text).
Formatting is included in delivery idempotency and summary change detection.
Long HTML sends split at visible text boundaries with balanced tags;
malformed HTML is rejected before the first API call. Telegram can still
reject unsupported attributes or invalid links; errors are reported rather
than blindly retried. HTML-escape untrusted text at the source.

The legacy `send_telegram` compatibility tool remains plain text.

## Current production and deployment boundary

As of 18 November 2026, Telegram is already running independently with its
existing image and original SQLite path under the Switchboard production
root. The Core/Queue modular cutover deliberately **did not** rebuild or
replace the Telegram process. Core's `compose.yaml` contains an optional
Telegram service profile that should remain inert until a targeted
Telegram cutover is planned.

A Git merge or green test run is **not** a deployment. The standalone
`compose.yaml` in this repository is for isolated staging; do not launch
it using the production project name/state, and never run global Compose
up/down or `--remove-orphans` on the live stack. The historical
`deploy-telegram.sh` instructions from the retired monorepo are obsolete.

### Targeted production cutover checklist (not yet performed)

1. Record the currently running Telegram container ID, image digest,
   configuration and private networks, as well as its Docker Compose owner.
2. Verify the new image's `/mcp/`, `/internal/*`, health and tool contracts;
   refresh Core tool schemas for the intentional T3 argument change. Use
   isolated automated tests before any explicitly approved live acceptance.
3. Check SQLite migration with the offline preflight below. It uses SQLite's
   online backup API to create a consistent **temporary copy**, validates the
   encryption key, applies current schema migrations only to the copy, and
   compares pre-/post-migration protected row data. Retain a separate durable
   matched backup (including rollback image/config and the original key).
4. Verify the service's container UID/GID can access the existing state,
   and preserve the exact original `TELEGRAM_ENCRYPTION_KEY`,
   `TELEGRAM_ADMIN_TOKEN`, mounted paths, DNS name and network aliases.
5. Validate a selected-service Compose config and rollback plan; schedule
   a single controlled container replacement. Do not recreate Core,
   Manager, Queue or unrelated upstreams.
6. After cutover, verify /health, source discovery and public contracts,
   management API through Manager, Telegram discovery receiver status and
   saved destinations. Exercise real sending only with explicit approval.
7. Keep the matched old image/config and SQLite backup until explicitly
   retiring rollback.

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
  --db /home/onogai/nogai-mcp-homelab/state/telegram/telegram.sqlite3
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
