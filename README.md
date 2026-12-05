# Switchboard Telegram

A private Telegram add-on for registered bots, named chat aliases, sending messages,
and reading incoming text and button answers. It owns SQLite state and exposes
MCP plus a private management API. Core owns MCP tool permissions.

## Model

- A bot is a registered Telegram bot, with an encrypted token.
- A chat alias is a stable name for a particular bot/chat pair. Rebinding creates
  a new binding ID, so previous sends, idempotency keys and buttons cannot follow
  the alias to a different chat.
- An inbox is optional for private chat aliases. It stores pending text or
  choice answers until the client acknowledges their item IDs.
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

Install and update using the Switchboard schema-v2 installer. The managed
Compose uses private MCP (port 8781), a private token-protected `/internal/*`
management API, mounted secrets, and persistent SQLite. The receiver gate is
`state/database/receiver.enabled`. Never run two receivers for the same bot.
Use a disposable staging database for tests.

The [semantic migration](docs/change-requests/telegram-vocabulary.md) changes
public contracts and persistent schema. Do not deploy until the database copy
preflight, gate rename, consumer migration and Core registry refresh are planned.
Run `bash scripts/test.sh` for isolated tests. No production credentials are needed.

See [Inbox webhooks](docs/inbox-webhooks.md) for availability notifications.
