# Switchboard Telegram

A private Telegram add-on for registered bots, named chat aliases, sending messages,
and reading incoming text and button answers. It owns SQLite state and exposes
MCP plus a private management API. Core owns MCP tool permissions.

## Model

- A bot is a registered Telegram bot, with an encrypted token.
- A chat alias is a stable name for a particular bot/chat pair. Rebinding creates
  a new binding ID, so previous sends, idempotency keys and buttons cannot follow
  the alias to a different chat.
- An inbox is optional for private chats and groups. Private inboxes store text
  and choice answers; group inboxes store only choice answers.
  Items remain pending until acknowledged.
- A choice message offers 2–8 options and accepts at most one answer before expiry.

## MCP tools

| Tool | Purpose |
| --- | --- |
| `list_chat_aliases` | List enabled chat aliases and whether their inbox is enabled |
| `telegram_send` | Send text or Telegram HTML to a chat alias |
| `telegram_send_choices` | Send one message with a finite set of answers |
| `telegram_inbox_read` | Read pending inbox items, optionally filtering by alias, item type, reference |
| `telegram_inbox_ack` | Acknowledge explicit successfully processed item IDs |
| `telegram_inbox_add_webhook` | Register an empty POST notification for pending items |
| `telegram_inbox_list_webhooks` | Inspect webhook configuration and last attempt |
| `telegram_inbox_remove_webhook` | Remove a webhook without touching pending items |

See [Inbox](docs/inbound-inbox.md) and [Choice messages](docs/interactive-messages.md).
Core prefixes upstream names as configured; the production list tool is
`telegram_list_chat_aliases`.

## Deployment

Integrated installation from the Switchboard checkout:
`./switchboard addon install https://github.com/onogai/agent-switchboard-telegram.git`.
Standalone: clone using `git clone --recurse-submodules https://github.com/onogai/agent-switchboard-telegram.git`
and run `./install_standalone.sh` as a non-root Docker operator. After updates
initialize the pinned dependency with `git submodule update --init --recursive`.

Both entry points use the same deployment code. The add-on owns the persistent
SQLite database and encryption/admin credentials; Switchboard registers the
anonymous private MCP and bearer-protected UI. Integrated deployment publishes
no host ports. Standalone exposes port 8781 only on loopback and defaults to
`$HOME/.local/share/switchboard-addons/telegramhub`; its UI requires the admin bearer.

Integrated state is `<deployment-root>/addons/<instance>/state`.
Retain `database/telegram.sqlite3`, `secrets/encryptionkey`,
`secrets/admintoken` and the existing `database/receiver.enabled` gate (0600).
Fresh installations leave the gate absent. Explicitly create it with
`(umask 077; touch <state>/database/receiver.enabled)` only when ready to
activate the receiver and notifier. Never run two receivers for the same bot.
Production migration and preservation of old state are separate from installation.
Use disposable staging data for tests.

The [semantic migration](docs/change-requests/telegram-vocabulary.md) changes
public contracts and persistent schema. Do not deploy until the database copy
preflight, gate rename, consumer migration and Core registry refresh are planned.
Run `bash scripts/test.sh` on an isolated non-root Docker host for unit tests and native deployment smoke. No production credentials are needed. Startup validates all retained encrypted bot
credentials against the supplied key, including disabled bots. CI also tests a
separate temporary image using `tests/mock_send_entrypoint.py` to exercise real
Bot API HTTP sends and persistent idempotency via Core; the production image
and configuration do not enable that entry point.

See [Inbox webhooks](docs/inbox-webhooks.md) for availability notifications.
