"""One-time upgrades from pre-chat-alias Telegram databases."""
from contextlib import closing
from datetime import datetime, timezone
import uuid


def now():
    return datetime.now(timezone.utc).isoformat()


def upgrade_legacy_schema(self):
    with closing(self.connect()) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS bots(
                id TEXT PRIMARY KEY, username TEXT NOT NULL, label TEXT NOT NULL,
                encrypted_token TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS destinations(
                slug TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id),
                chat_id TEXT NOT NULL, label TEXT NOT NULL, chat_type TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL,
                UNIQUE(bot_id,chat_id)
            );
            CREATE TABLE IF NOT EXISTS deliveries(
                id TEXT PRIMARY KEY, destination TEXT NOT NULL,
                operation TEXT NOT NULL, idempotency_key TEXT UNIQUE,
                request_hash TEXT NOT NULL, status TEXT NOT NULL,
                message_ids TEXT NOT NULL DEFAULT '[]',
                parts_sent INTEGER NOT NULL DEFAULT 0,
                error_code TEXT, telegram_error_code INTEGER, error_description TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS deliveries_created ON deliveries(created_at DESC);
            CREATE TABLE IF NOT EXISTS discovery_offsets(
                bot_id TEXT PRIMARY KEY REFERENCES bots(id),
                next_offset INTEGER NOT NULL, last_update_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS inbox_scopes(
                id TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id),
                chat_id TEXT NOT NULL, sender_id TEXT NOT NULL,
                granted_at INTEGER NOT NULL,
                UNIQUE(bot_id,chat_id,sender_id)
            );
            CREATE TABLE IF NOT EXISTS inbox_events(
                id TEXT PRIMARY KEY, scope_id TEXT NOT NULL
                    REFERENCES inbox_scopes(id) ON DELETE CASCADE,
                bot_id TEXT NOT NULL, chat_id TEXT NOT NULL, sender_id TEXT NOT NULL,
                chat_type TEXT NOT NULL, update_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL, message_date INTEGER NOT NULL,
                event_type TEXT NOT NULL, text TEXT NOT NULL, received_at TEXT NOT NULL,
                UNIQUE(bot_id,chat_id,message_id)
            );
            CREATE INDEX IF NOT EXISTS inbox_scope_events ON inbox_events(scope_id);
            CREATE TABLE IF NOT EXISTS inbox_overflow(
                bot_id TEXT PRIMARY KEY REFERENCES bots(id),
                first_at TEXT NOT NULL, last_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS discovered_chats(
                bot_id TEXT NOT NULL REFERENCES bots(id),
                chat_id TEXT NOT NULL, title TEXT NOT NULL,
                chat_type TEXT NOT NULL, source TEXT NOT NULL,
                present INTEGER NOT NULL DEFAULT 1,
                ignored INTEGER NOT NULL DEFAULT 0,
                first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
                PRIMARY KEY(bot_id, chat_id)
            );
            CREATE TABLE IF NOT EXISTS destination_bindings(
                id TEXT PRIMARY KEY, slug TEXT NOT NULL, bot_id TEXT NOT NULL,
                chat_id TEXT NOT NULL, chat_type TEXT NOT NULL,
                created_at TEXT NOT NULL, retired_at TEXT
            );
            CREATE TABLE IF NOT EXISTS archived_summaries(
                binding_id TEXT NOT NULL REFERENCES destination_bindings(id),
                destination TEXT NOT NULL, bot_id TEXT NOT NULL,
                chat_id TEXT NOT NULL, summary_key TEXT NOT NULL,
                message_id TEXT NOT NULL, content_hash TEXT NOT NULL,
                pinned INTEGER NOT NULL, updated_at TEXT NOT NULL,
                archived_at TEXT NOT NULL,
                PRIMARY KEY(binding_id, summary_key)
            );
            CREATE TABLE IF NOT EXISTS summaries(
                destination TEXT NOT NULL REFERENCES destinations(slug),
                summary_key TEXT NOT NULL, message_id TEXT NOT NULL,
                content_hash TEXT NOT NULL, pinned INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL, PRIMARY KEY(destination,summary_key)
            );
        """)
    # Additive migration for deployed SQLite databases.
    with closing(self.connect()) as db, db:
        columns = {r["name"] for r in db.execute("PRAGMA table_info(deliveries)")}
        if "telegram_error_code" not in columns:
            db.execute("ALTER TABLE deliveries ADD COLUMN telegram_error_code INTEGER")
        if "error_description" not in columns:
            db.execute("ALTER TABLE deliveries ADD COLUMN error_description TEXT")
    # Add immutable physical binding generations without dropping existing tables.
    # This is deliberately an additive migration: old delivery IDs and summaries
    # remain in place, and no stored Bot API credentials are touched.
    with closing(self.connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        dcols = {r["name"] for r in db.execute("PRAGMA table_info(destinations)")}
        if "binding_id" not in dcols:
            db.execute("ALTER TABLE destinations ADD COLUMN binding_id TEXT")
        lcols = {r["name"] for r in db.execute("PRAGMA table_info(deliveries)")}
        for column in ("binding_id", "bot_id", "chat_id", "logical_idempotency_key"):
            if column not in lcols:
                db.execute(f"ALTER TABLE deliveries ADD COLUMN {column} TEXT")
        for row in db.execute("SELECT * FROM destinations").fetchall():
            binding = row["binding_id"] or str(uuid.uuid4())
            db.execute("""INSERT OR IGNORE INTO destination_bindings
                (id,slug,bot_id,chat_id,chat_type,created_at)
                VALUES(?,?,?,?,?,?)""", (binding, row["slug"], row["bot_id"],
                  row["chat_id"], row["chat_type"], row["created_at"]))
            db.execute("UPDATE destinations SET binding_id=? WHERE slug=?",
                       (binding, row["slug"]))
        # Historical delivery rows predate physical-route snapshots. Assign
        # the currently known binding (the old system never supported rebind).
        for row in db.execute(
            "SELECT id,destination,idempotency_key FROM deliveries "
            "WHERE binding_id IS NULL").fetchall():
            route = db.execute(
                "SELECT binding_id,bot_id,chat_id FROM destinations WHERE slug=?",
                (row["destination"],)).fetchone()
            if route:
                binding, bot_id, chat_id = tuple(route)
            else:
                # Orphaned/legacy data cannot be mapped to a Telegram chat.
                # Preserve it in a separate non-routable history generation.
                binding = str(uuid.uuid5(uuid.NAMESPACE_URL,
                                         "telegram-legacy:" + row["destination"]))
                bot_id, chat_id = "", ""
                db.execute("""INSERT OR IGNORE INTO destination_bindings
                    (id,slug,bot_id,chat_id,chat_type,created_at,retired_at)
                    VALUES(?,?,?,?,?,?,?)""",
                    (binding, row["destination"], "", "", "unknown", now(), now()))
            # Unique legacy keys are namespaced per binding once. New work can
            # reuse the same logical idempotency key after rebind or delete.
            scoped = f"{binding}:{row['idempotency_key']}" if row["idempotency_key"] else None
            db.execute("""UPDATE deliveries SET binding_id=?,bot_id=?,chat_id=?,
                idempotency_key=?,logical_idempotency_key=? WHERE id=?""",
                (binding, bot_id, chat_id, scoped, row["idempotency_key"], row["id"]))
    _initialize_interactive(self)
    _initialize_destination_inbound(self)
    self.path.chmod(0o600)

def _initialize_destination_inbound(self):
    # One-time attachment of unambiguous legacy private grants. Do not
    # infer authority from an outbound route or attach a retired grant.
    with closing(self.connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        columns = {r["name"] for r in db.execute("PRAGMA table_info(inbox_scopes)")}
        if "binding_id" not in columns:
            db.execute("ALTER TABLE inbox_scopes ADD COLUMN binding_id TEXT REFERENCES destination_bindings(id)")
            db.execute("""UPDATE inbox_scopes AS s SET binding_id=(
                SELECT d.binding_id FROM destinations d
                WHERE d.bot_id=s.bot_id AND d.chat_id=s.chat_id
                    AND d.chat_type='private' AND s.sender_id=s.chat_id
                    AND NOT EXISTS (SELECT 1 FROM destination_bindings h
                        WHERE h.bot_id=s.bot_id AND h.chat_id=s.chat_id
                        AND h.retired_at IS NOT NULL
                        AND (strftime('%s',h.retired_at) IS NULL
                             OR CAST(strftime('%s',h.retired_at) AS INTEGER)>=s.granted_at))
                    AND NOT EXISTS (SELECT 1 FROM inbox_events e WHERE e.scope_id=s.id
                        AND (e.bot_id<>s.bot_id OR e.chat_id<>s.chat_id OR e.sender_id<>s.sender_id
                             OR e.chat_type<>'private' OR (e.event_type<>'text'
                                 AND (e.binding_id IS NULL OR e.binding_id<>d.binding_id))))
            )""")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS inbox_destination_binding
            ON inbox_scopes(binding_id) WHERE binding_id IS NOT NULL""")

def _initialize_interactive(self):
    # Replace T1's table-level message uniqueness with a text-only index.
    # Keep original columns and row order so existing pending reads survive.
    with closing(self.connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        columns = {r["name"] for r in db.execute("PRAGMA table_info(inbox_events)")}
        if "callback_id" not in columns:
            db.execute("ALTER TABLE inbox_events RENAME TO inbox_events_t1")
            db.execute("""CREATE TABLE inbox_events(
                id TEXT PRIMARY KEY, scope_id TEXT NOT NULL
                    REFERENCES inbox_scopes(id) ON DELETE CASCADE,
                bot_id TEXT NOT NULL, chat_id TEXT NOT NULL, sender_id TEXT NOT NULL,
                chat_type TEXT NOT NULL, update_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL, message_date INTEGER NOT NULL,
                event_type TEXT NOT NULL, text TEXT NOT NULL, received_at TEXT NOT NULL,
                callback_id TEXT, request_id TEXT, binding_id TEXT,
                context TEXT, choice_id TEXT
            )""")
            fields = ("rowid,id,scope_id,bot_id,chat_id,sender_id,chat_type,update_id,"
                      "message_id,message_date,event_type,text,received_at")
            db.execute(f"INSERT INTO inbox_events({fields}) SELECT {fields} FROM inbox_events_t1")
            db.execute("DROP TABLE inbox_events_t1")
        db.execute("CREATE INDEX IF NOT EXISTS inbox_scope_events ON inbox_events(scope_id)")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS inbox_text_message
            ON inbox_events(bot_id,chat_id,message_id) WHERE event_type='text'""")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS inbox_callback_identity
            ON inbox_events(bot_id,callback_id) WHERE callback_id IS NOT NULL""")
        db.execute("""CREATE TABLE IF NOT EXISTS interactive_requests(
            id TEXT PRIMARY KEY REFERENCES deliveries(id),
            event_type TEXT NOT NULL, context TEXT NOT NULL, choices TEXT NOT NULL,
            responders TEXT NOT NULL, policy TEXT NOT NULL, expires_at INTEGER NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS interactive_responses(
            request_id TEXT NOT NULL REFERENCES interactive_requests(id) ON DELETE CASCADE,
            scope_id TEXT NOT NULL, bot_id TEXT NOT NULL, callback_id TEXT NOT NULL,
            PRIMARY KEY(request_id,scope_id), UNIQUE(bot_id,callback_id)
        )""")
