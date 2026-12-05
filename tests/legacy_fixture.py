"""Reverse only the naming migration to build historical database fixtures."""
import json

from telegram_service.schema import TABLE_RENAMES, COLUMN_RENAMES, INDEX_RENAMES


def to_legacy_schema(store):
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DROP TABLE IF EXISTS inbox_webhooks")
        db.execute("ALTER TABLE choice_messages ADD COLUMN responders TEXT NOT NULL DEFAULT '{}'")
        db.execute("ALTER TABLE choice_messages ADD COLUMN policy TEXT NOT NULL DEFAULT 'once'")
        for row in db.execute("""SELECT c.id,c.inbox_id,s.chat_id
                FROM choice_messages c JOIN sends s ON s.id=c.id""").fetchall():
            responders = {row["chat_id"]: row["inbox_id"]} if row["inbox_id"] else {}
            db.execute("UPDATE choice_messages SET responders=? WHERE id=?",
                       (json.dumps(responders), row["id"]))
        db.execute("ALTER TABLE choice_messages DROP COLUMN inbox_id")
        for old_table, renames in COLUMN_RENAMES.items():
            table = TABLE_RENAMES.get(old_table, old_table)
            for old, new in reversed(list(renames.items())):
                db.execute(f'ALTER TABLE "{table}" RENAME COLUMN "{new}" TO "{old}"')
        for old, new in reversed(list(TABLE_RENAMES.items())):
            db.execute(f'ALTER TABLE "{new}" RENAME TO "{old}"')
        for old, new in INDEX_RENAMES.items():
            sql = db.execute("SELECT sql FROM sqlite_master WHERE name=?", (new,)).fetchone()[0]
            db.execute(f'DROP INDEX "{new}"')
            db.execute(sql.replace(new, old, 1))
