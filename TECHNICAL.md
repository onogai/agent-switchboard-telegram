# Telegram — architecture and operations

## Components

`app.py` exposes MCP and private administration; `service.py` implements
bot registration, chat alias registration, sends and choice messages.
`store.py` owns SQLite operations; `schema.py` owns its current schema and
one-time migration; `legacy_schema.py` upgrades historical DBs only.
`receiver.py` polls Telegram updates; `bot_api.py` calls Telegram Bot API;
`formatting.py` validates and splits text/HTML.

Core grants are the only MCP caller authorization. The private management API
requires the admin bearer token. The Manager UI is served by this add-on and
proxied by Core. No public host ports.

## Receiver

One receiver loops over enabled bots sequentially. getUpdates long polling
waits up to 30 seconds; HTTP timeout is 45 seconds. Other Telegram calls use
15 seconds. Successful rounds immediately repoll; unsuccessful rounds back
off five seconds. The managed gate is checked before each poll; an in-flight
request may settle after the gate closes. Existing Telegram webhooks and
receiver conflicts are diagnosed, never automatically removed.

The receiver processes chat discovery metadata, human private text and choice
callbacks. Pending items and Telegram update offsets commit together. Inbox
capacity is 1000 items globally; a full inbox stops advancement before the
next eligible update. Retention at Telegram is finite. Callback acknowledgments
and best-effort message edits occur only after durable acceptance. Receiver
availability is reported separately from already stored items.

## Sends

Each send records its request fingerprint, binding, optional idempotency
key and Telegram result. Binding-scoped keys prevent duplicates across retries
without conflating a rebound alias. `accepted` means Telegram API accepted
the request, not that the human read it. `failed` means definite rejection,
`unknown` is an uncertain outcome, and `partial` means some parts succeeded.
Never blindly resend unknown or partial attempts with a new key.
Long text/HTML splits by visible UTF-16 length with balanced tags; choice
messages must fit one Telegram message. The in-process send lock protects
send settlement against callback validation and rebind. It is not a queue.

## Managed update

Keep SQLite, existing Fernet key or managed encryption seed, and admin token.
Native installers retain the existing receiver gate; fresh installation leaves it absent. Do not run simultaneous receivers.
See [migration and rollout](docs/change-requests/telegram-vocabulary.md).

The read-only preflight `python3 scripts/preflight_sqlite.py --db /path/to/telegram.sqlite3`
uses a disposable SQLite online backup, checks integrity and decrypts bot
credentials with the supplied existing Fernet key, and verifies preserved rows
and renamed columns. The input database is not changed. CI uses fake Telegram
and disposable SQLite.

## Inbox webhooks

`notifier.py` runs a separate local SQLite check and sends empty POST requests
for pending matching items. No Telegram API receiver changes, event payloads,
notification queue, or Tasks dependency. See [Inbox webhooks](docs/inbox-webhooks.md).
