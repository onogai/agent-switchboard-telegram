"""Current SQLite schema and one-time semantic rename. Preserve all stable IDs."""
import json
from contextlib import closing

from .legacy_schema import upgrade_legacy_schema

TABLE_RENAMES = {
    "destinations": "chat_aliases",
    "destination_bindings": "chat_bindings",
    "deliveries": "sends",
    "discovery_offsets": "update_offsets",
    "inbox_scopes": "inboxes",
    "inbox_events": "inbox_items",
    "interactive_requests": "choice_messages",
    "interactive_responses": "answered_messages"
}
COLUMN_RENAMES = {
    "destinations": {
        "slug": "alias"
    },
    "destination_bindings": {
        "slug": "alias"
    },
    "deliveries": {
        "destination": "chat_alias",
        "idempotency_key": "scoped_idempotency_key",
        "logical_idempotency_key": "idempotency_key"
    },
    "inbox_scopes": {
        "granted_at": "created_at"
    },
    "inbox_events": {
        "scope_id": "inbox_id",
        "event_type": "item_type",
        "request_id": "choice_message_id",
        "context": "reference"
    },
    "interactive_requests": {
        "event_type": "item_type",
        "context": "reference"
    },
    "interactive_responses": {
        "request_id": "choice_message_id",
        "scope_id": "inbox_id"
    },
    "summaries": {
        "destination": "chat_alias"
    },
    "archived_summaries": {
        "destination": "chat_alias"
    }
}
INDEX_RENAMES = {
    "deliveries_created": "sends_created",
    "inbox_scope_events": "inbox_items_by_inbox",
    "inbox_destination_binding": "inbox_chat_binding"
}
REQUIRED_TABLES = set(["bots","chat_aliases","sends","update_offsets","chat_bindings","inboxes","inbox_items","inbox_overflow","discovered_chats","archived_summaries","summaries","choice_messages","answered_messages"])

_SCHEMA = """
CREATE TABLE bots(
 id TEXT PRIMARY KEY, username TEXT NOT NULL, label TEXT NOT NULL,
 encrypted_token TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL);
CREATE TABLE chat_aliases(
 alias TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id),
 chat_id TEXT NOT NULL, label TEXT NOT NULL, chat_type TEXT NOT NULL,
 enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, binding_id TEXT,
 UNIQUE(bot_id,chat_id));
CREATE TABLE sends(
 id TEXT PRIMARY KEY, chat_alias TEXT NOT NULL, operation TEXT NOT NULL,
 scoped_idempotency_key TEXT UNIQUE, request_hash TEXT NOT NULL, status TEXT NOT NULL,
 message_ids TEXT NOT NULL DEFAULT '[]', parts_sent INTEGER NOT NULL DEFAULT 0,
 error_code TEXT, telegram_error_code INTEGER, error_description TEXT,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 binding_id TEXT, bot_id TEXT, chat_id TEXT, idempotency_key TEXT);
CREATE INDEX sends_created ON sends(created_at DESC);
CREATE TABLE update_offsets(
 bot_id TEXT PRIMARY KEY REFERENCES bots(id), next_offset INTEGER NOT NULL, last_update_at TEXT NOT NULL);
CREATE TABLE chat_bindings(
 id TEXT PRIMARY KEY, alias TEXT NOT NULL, bot_id TEXT NOT NULL, chat_id TEXT NOT NULL,
 chat_type TEXT NOT NULL, created_at TEXT NOT NULL, retired_at TEXT);
CREATE TABLE inboxes(
 id TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id), chat_id TEXT NOT NULL,
 sender_id TEXT NOT NULL, created_at INTEGER NOT NULL, binding_id TEXT REFERENCES chat_bindings(id),
 UNIQUE(bot_id,chat_id,sender_id));
CREATE UNIQUE INDEX inbox_chat_binding ON inboxes(binding_id) WHERE binding_id IS NOT NULL;
CREATE TABLE inbox_items(
 id TEXT PRIMARY KEY, inbox_id TEXT NOT NULL REFERENCES inboxes(id) ON DELETE CASCADE,
 bot_id TEXT NOT NULL, chat_id TEXT NOT NULL, sender_id TEXT NOT NULL, chat_type TEXT NOT NULL,
 update_id INTEGER NOT NULL, message_id INTEGER NOT NULL, message_date INTEGER NOT NULL,
 item_type TEXT NOT NULL, text TEXT NOT NULL, received_at TEXT NOT NULL,
 callback_id TEXT, choice_message_id TEXT, binding_id TEXT, reference TEXT, choice_id TEXT);
CREATE INDEX inbox_items_by_inbox ON inbox_items(inbox_id);
CREATE UNIQUE INDEX inbox_text_message ON inbox_items(bot_id,chat_id,message_id) WHERE item_type='text';
CREATE UNIQUE INDEX inbox_callback_identity ON inbox_items(bot_id,callback_id) WHERE callback_id IS NOT NULL;
CREATE TABLE inbox_overflow(
 bot_id TEXT PRIMARY KEY REFERENCES bots(id), first_at TEXT NOT NULL, last_at TEXT NOT NULL);
CREATE TABLE discovered_chats(
 bot_id TEXT NOT NULL REFERENCES bots(id), chat_id TEXT NOT NULL, title TEXT NOT NULL,
 chat_type TEXT NOT NULL, source TEXT NOT NULL, present INTEGER NOT NULL DEFAULT 1,
 ignored INTEGER NOT NULL DEFAULT 0, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
 PRIMARY KEY(bot_id,chat_id));
CREATE TABLE archived_summaries(
 binding_id TEXT NOT NULL REFERENCES chat_bindings(id), chat_alias TEXT NOT NULL,
 bot_id TEXT NOT NULL, chat_id TEXT NOT NULL, summary_key TEXT NOT NULL, message_id TEXT NOT NULL,
 content_hash TEXT NOT NULL, pinned INTEGER NOT NULL, updated_at TEXT NOT NULL, archived_at TEXT NOT NULL,
 PRIMARY KEY(binding_id,summary_key));
CREATE TABLE summaries(
 chat_alias TEXT NOT NULL REFERENCES chat_aliases(alias), summary_key TEXT NOT NULL,
 message_id TEXT NOT NULL, content_hash TEXT NOT NULL, pinned INTEGER NOT NULL DEFAULT 0,
 updated_at TEXT NOT NULL, PRIMARY KEY(chat_alias,summary_key));
CREATE TABLE choice_messages(
 id TEXT PRIMARY KEY REFERENCES sends(id), item_type TEXT NOT NULL, reference TEXT NOT NULL,
 choices TEXT NOT NULL, expires_at INTEGER NOT NULL, inbox_id TEXT);
CREATE TABLE answered_messages(
 choice_message_id TEXT NOT NULL REFERENCES choice_messages(id) ON DELETE CASCADE,
 inbox_id TEXT NOT NULL, bot_id TEXT NOT NULL, callback_id TEXT NOT NULL,
 PRIMARY KEY(choice_message_id,inbox_id), UNIQUE(bot_id,callback_id));
"""


_WEBHOOK_SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox_webhooks(
 id TEXT PRIMARY KEY, inbox_id TEXT NOT NULL REFERENCES inboxes(id) ON DELETE CASCADE,
 item_type TEXT, webhook_url TEXT NOT NULL, repeat_interval_seconds INTEGER NOT NULL,
 created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS inbox_webhooks_by_inbox ON inbox_webhooks(inbox_id);
"""


def table_names(db):
    return {r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def initialize_schema(store):
    from .store import validate_bot_credentials
    with closing(store.connect()) as db, db:
        tables = table_names(db)
        if "bots" in tables:
            validate_bot_credentials(db, store.cipher)
        db.execute("PRAGMA journal_mode=WAL")
        if "chat_aliases" in tables:
            if not REQUIRED_TABLES <= tables or set(TABLE_RENAMES) & tables:
                raise RuntimeError("Incomplete or mixed Telegram schema")
            db.executescript(_WEBHOOK_SCHEMA)
            return
        if not tables:
            db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA + _WEBHOOK_SCHEMA + "\nCOMMIT;")
            return
        if "destinations" not in tables or set(TABLE_RENAMES.values()) & tables:
            raise RuntimeError("Unrecognized or mixed Telegram schema")
    upgrade_legacy_schema(store)
    with closing(store.connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for old, new in TABLE_RENAMES.items():
            db.execute(f'ALTER TABLE "{old}" RENAME TO "{new}"')
        for old_table, renames in COLUMN_RENAMES.items():
            table = TABLE_RENAMES.get(old_table, old_table)
            for old, new in renames.items():
                db.execute(f'ALTER TABLE "{table}" RENAME COLUMN "{old}" TO "{new}"')
        # A private chat has exactly one eligible responder. Old requests without
        # a matching entry stay inert, just as before the migration.
        db.execute("ALTER TABLE choice_messages ADD COLUMN inbox_id TEXT")
        for row in db.execute("""SELECT c.id,c.responders,s.chat_id
                FROM choice_messages c JOIN sends s ON s.id=c.id""").fetchall():
            responders = json.loads(row["responders"])
            if not isinstance(responders, dict):
                raise RuntimeError("Invalid legacy choice responder map")
            inbox_id = responders.get(row["chat_id"])
            if inbox_id is not None and not isinstance(inbox_id, str):
                raise RuntimeError("Invalid legacy choice inbox identity")
            db.execute("UPDATE choice_messages SET inbox_id=? WHERE id=?", (inbox_id, row["id"]))
        db.execute("ALTER TABLE choice_messages DROP COLUMN responders")
        db.execute("ALTER TABLE choice_messages DROP COLUMN policy")
        # Normalize the operation label, not the historical request fingerprint.
        db.execute("UPDATE sends SET operation='choices' WHERE operation='interactive'")
        for old, new in INDEX_RENAMES.items():
            row = db.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (old,)).fetchone()
            if row is None or not row[0]:
                raise RuntimeError("Missing legacy Telegram index")
            sql = row[0].replace(old, new, 1)
            db.execute(f'DROP INDEX "{old}"')
            db.execute(sql)
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise RuntimeError("Telegram schema foreign key check failed")
        if not REQUIRED_TABLES <= table_names(db):
            raise RuntimeError("Incomplete Telegram schema migration")
        for statement in _WEBHOOK_SCHEMA.strip().split(";"):
            if statement.strip():
                db.execute(statement)
