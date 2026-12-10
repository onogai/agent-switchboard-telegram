"""SQLite storage for Telegram bots, chat aliases, sends and inboxes."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken

CHAT_ALIAS = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
MAX_PENDING_ITEMS = 1000
MAX_INBOXES = 1000
MAX_READ_ITEMS = 10
MAX_CHOICE_MESSAGES = 1000
MAX_INBOX_WEBHOOKS = 100
ITEM_TYPE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_INBOX_ID = re.compile(r"^[0-9a-f]{32}$")


class TelegramAddonError(ValueError):
    pass


def now():
    return datetime.now(timezone.utc).isoformat()


def send_request_hash(operation: str, chat_alias: str, payload: dict) -> str:
    canonical = json.dumps([operation, chat_alias, payload], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def validate_bot_credentials(db, cipher):
    """Fail closed on mismatched keys, including credentials of disabled bots."""
    for (encrypted,) in db.execute("SELECT encrypted_token FROM bots"):
        try:
            cipher.decrypt(encrypted.encode("ascii"))
        except (InvalidToken, ValueError, AttributeError):
            raise RuntimeError("Stored Telegram bot credential cannot be decrypted") from None


class Store:
    def __init__(self, path: Path, encryption_key: str):
        self.path = Path(path)
        if not encryption_key:
            raise RuntimeError("TELEGRAM_ENCRYPTION_KEY is required")
        self.cipher = Fernet(encryption_key.encode("ascii"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_symlink():
            raise RuntimeError("Telegram DB cannot be a symlink")
        self.initialize()

    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=15000")
        return db

    def initialize(self):
        from .schema import initialize_schema
        initialize_schema(self)
        self.path.chmod(0o600)

    @staticmethod
    def _delete_expired_choice_messages(db):
        db.execute("DELETE FROM choice_messages WHERE expires_at<=?", (int(time.time()),))

    def delete_expired_choice_messages(self):
        with self.connect() as db:
            self._delete_expired_choice_messages(db)


    def add_bot(self, bot_id: str, username: str, label: str, token: str) -> dict:
        if not bot_id.isdigit() or not token or not label.strip():
            raise TelegramAddonError("Invalid bot ID, token or label")
        encrypted = self.cipher.encrypt(token.encode()).decode()
        with self.connect() as db:
            db.execute("INSERT INTO bots(id,username,label,encrypted_token,created_at) "
                       "VALUES(?,?,?,?,?)", (bot_id, username, label.strip(), encrypted, now()))
        return {"id": bot_id, "username": username, "label": label.strip(), "enabled": True}

    def list_bots(self) -> list[dict]:
        with self.connect() as db:
            return [{"id": row["id"], "username": row["username"],
                     "label": row["label"], "enabled": bool(row["enabled"])}
                    for row in db.execute("SELECT * FROM bots ORDER BY label")]

    def set_bot(self, bot_id: str, enabled: bool) -> dict:
        if type(enabled) is not bool:
            raise TelegramAddonError("enabled must be a boolean")
        with self.connect() as db:
            changed = db.execute("UPDATE bots SET enabled=? WHERE id=?", (int(enabled), bot_id))
            if not changed.rowcount:
                raise TelegramAddonError("Unknown bot")
        return {"id": bot_id, "enabled": enabled}

    def bot_token(self, bot_id: str) -> str:
        with self.connect() as db:
            row = db.execute("SELECT encrypted_token,enabled FROM bots WHERE id=?", (bot_id,)).fetchone()
        if row is None or not row["enabled"]:
            raise TelegramAddonError("Bot is unavailable")
        try:
            return self.cipher.decrypt(row["encrypted_token"].encode()).decode()
        except InvalidToken:
            raise RuntimeError("Telegram token cannot be decrypted") from None

    def add_chat_alias(self, alias: str, bot_id: str, chat_id: str,
                        label: str, chat_type: str) -> dict:
        if not isinstance(alias, str) or not CHAT_ALIAS.fullmatch(alias):
            raise TelegramAddonError("Chat alias must start with a letter and contain 2-64 lowercase characters")
        if not isinstance(chat_id, str) or not re.fullmatch(r"-?[0-9]{1,20}", chat_id):
            raise TelegramAddonError("A numeric Telegram chat ID is required")
        if not isinstance(label, str) or not label.strip() or len(label) > 120:
            raise TelegramAddonError("Invalid chat alias label")
        if chat_type not in {"private", "group", "supergroup", "channel"}:
            raise TelegramAddonError("Invalid Telegram chat type")
        binding = str(uuid.uuid4())
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT enabled FROM bots WHERE id=?", (bot_id,)).fetchone()
            if row is None or not row["enabled"]:
                raise TelegramAddonError("Bot is unavailable")
            db.execute("""INSERT INTO chat_aliases
                (alias,bot_id,chat_id,label,chat_type,created_at,binding_id)
                VALUES(?,?,?,?,?,?,?)""",
                (alias, bot_id, chat_id, label.strip(), chat_type, now(), binding))
            db.execute("""INSERT INTO chat_bindings
                (id,alias,bot_id,chat_id,chat_type,created_at)
                VALUES(?,?,?,?,?,?)""",
                (binding, alias, bot_id, chat_id, chat_type, now()))
        return self.get_chat_alias(alias)

    def get_chat_alias(self, alias: str) -> dict:
        with self.connect() as db:
            row = db.execute("""SELECT d.*, b.enabled AS bot_enabled,
                    s.id IS NOT NULL AS inbox_enabled,
                    (SELECT COUNT(*) FROM inbox_items e WHERE e.inbox_id=s.id) AS inbox_pending
                FROM chat_aliases d JOIN bots b ON b.id=d.bot_id
                LEFT JOIN inboxes s ON s.binding_id=d.binding_id
                    AND s.bot_id=d.bot_id AND s.chat_id=d.chat_id
                    AND s.sender_id=d.chat_id AND d.chat_type IN ('private','group','supergroup')
                WHERE d.alias=?""", (alias,)).fetchone()
        if row is None:
            raise TelegramAddonError("Unknown chat alias")
        return {"alias": row["alias"], "bot_id": row["bot_id"], "chat_id": row["chat_id"],
                "label": row["label"], "chat_type": row["chat_type"],
                "binding_id": row["binding_id"], "enabled": bool(row["enabled"]),
                "bot_enabled": bool(row["bot_enabled"]),
                "inbox_enabled": bool(row["inbox_enabled"]),
                "inbox_pending": row["inbox_pending"]}

    def list_chat_aliases(self, active_only: bool = False) -> list[dict]:
        with self.connect() as db:
            aliases = [r["alias"] for r in db.execute(
                "SELECT d.alias FROM chat_aliases d JOIN bots b ON b.id=d.bot_id "
                + ("WHERE d.enabled=1 AND b.enabled=1 " if active_only else "")
                + "ORDER BY d.alias")]
        return [self.get_chat_alias(alias) for alias in aliases]

    def chat_alias_impact(self, alias: str) -> dict:
        alias_record = self.get_chat_alias(alias)
        with self.connect() as db:
            summaries = db.execute("SELECT COUNT(*) FROM summaries WHERE chat_alias=?",
                                   (alias,)).fetchone()[0]
            sends = db.execute(
                "SELECT COUNT(*) FROM sends WHERE binding_id=?",
                (alias_record["binding_id"],)).fetchone()[0]
        return {"alias": alias, "binding_id": alias_record["binding_id"],
                "bot_id": alias_record["bot_id"], "chat_id": alias_record["chat_id"],
                "summary_count": summaries, "send_count": sends,
                "inbox_pending": alias_record["inbox_pending"],
                "inbox_enabled": alias_record["inbox_enabled"]}

    @staticmethod
    def _archive_summaries(db, alias_record: sqlite3.Row) -> int:
        # Retired feature: retain historical rows and their physical binding.
        rows = db.execute("SELECT * FROM summaries WHERE chat_alias=?",
                          (alias_record["alias"],)).fetchall()
        for entry in rows:
            db.execute("""INSERT INTO archived_summaries
                (binding_id,chat_alias,bot_id,chat_id,summary_key,message_id,
                 content_hash,pinned,updated_at,archived_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (alias_record["binding_id"], alias_record["alias"], alias_record["bot_id"], alias_record["chat_id"],
                 entry["summary_key"], entry["message_id"], entry["content_hash"],
                 entry["pinned"], entry["updated_at"], now()))
        db.execute("DELETE FROM summaries WHERE chat_alias=?", (alias_record["alias"],))
        return len(rows)

    @staticmethod
    def _expect_binding(db, alias: str, expected_binding_id: str):
        row = db.execute("SELECT * FROM chat_aliases WHERE alias=?", (alias,)).fetchone()
        if not row:
            raise TelegramAddonError("Unknown chat alias")
        if not isinstance(expected_binding_id, str) or row["binding_id"] != expected_binding_id:
            raise TelegramAddonError("Chat alias changed since review; refresh and try again")
        return row

    def delete_chat_alias(self, alias: str, expected_binding_id: str) -> dict:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            alias_record = self._expect_binding(db, alias, expected_binding_id)
            count = self._archive_summaries(db, alias_record)
            discarded = self._delete_inbox_for_binding(db, alias_record["binding_id"])
            db.execute("UPDATE chat_bindings SET retired_at=? WHERE id=?",
                       (now(), alias_record["binding_id"]))
            db.execute("DELETE FROM chat_aliases WHERE alias=?", (alias,))
        return {"deleted": True, "alias": alias, "retired_binding_id": expected_binding_id,
                "archived_summaries": count, "discarded_pending": discarded}

    def rebind_chat_alias(self, alias: str, expected_binding_id: str,
                           bot_id: str, chat_id: str, chat_type: str,
                           label: str) -> dict:
        if not isinstance(label, str) or not label.strip() or len(label) > 120:
            raise TelegramAddonError("Invalid chat alias label")
        if chat_type not in {"private", "group", "supergroup", "channel"}:
            raise TelegramAddonError("Invalid Telegram chat type")
        binding = str(uuid.uuid4())
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old = self._expect_binding(db, alias, expected_binding_id)
            candidate = db.execute("""SELECT present,ignored FROM discovered_chats
                WHERE bot_id=? AND chat_id=?""", (bot_id, chat_id)).fetchone()
            if not candidate or not candidate["present"] or candidate["ignored"]:
                raise TelegramAddonError("Target must be a present, non-ignored discovered chat")
            active_bot = db.execute("SELECT enabled FROM bots WHERE id=?", (bot_id,)).fetchone()
            if not active_bot or not active_bot["enabled"]:
                raise TelegramAddonError("Bot is unavailable")
            if old["bot_id"] == bot_id and old["chat_id"] == chat_id:
                raise TelegramAddonError("Chat alias already points to this chat")
            used = db.execute("""SELECT alias FROM chat_aliases
                WHERE bot_id=? AND chat_id=? AND alias<>?""",
                (bot_id, chat_id, alias)).fetchone()
            if used:
                raise TelegramAddonError("Chat already belongs to chat alias " + used["alias"])
            self._archive_summaries(db, old)
            discarded = self._delete_inbox_for_binding(db, old["binding_id"])
            db.execute("UPDATE chat_bindings SET retired_at=? WHERE id=?",
                       (now(), old["binding_id"]))
            db.execute("""INSERT INTO chat_bindings
                (id,alias,bot_id,chat_id,chat_type,created_at)
                VALUES(?,?,?,?,?,?)""",
                (binding, alias, bot_id, chat_id, chat_type, now()))
            db.execute("""UPDATE chat_aliases
                SET bot_id=?,chat_id=?,chat_type=?,label=?,binding_id=?
                WHERE alias=?""",
                (bot_id, chat_id, chat_type, label.strip(), binding, alias))
        return {**self.get_chat_alias(alias), "discarded_pending": discarded}

    def set_chat_alias_enabled(self, alias: str, enabled: bool) -> dict:
        if type(enabled) is not bool:
            raise TelegramAddonError("enabled must be a boolean")
        with self.connect() as db:
            changed = db.execute("UPDATE chat_aliases SET enabled=? WHERE alias=?", (int(enabled), alias))
            if not changed.rowcount:
                raise TelegramAddonError("Unknown chat alias")
        return self.get_chat_alias(alias)

    def active_chat_alias(self, alias: str) -> tuple[dict, str]:
        alias_record = self.get_chat_alias(alias)
        if not alias_record["enabled"] or not alias_record["bot_enabled"]:
            raise TelegramAddonError("Chat alias is disabled")
        return alias_record, self.bot_token(alias_record["bot_id"])

    def begin_send(self, chat_alias: str, operation: str, payload: dict,
              key: str | None, binding_id: str | None = None,
              choice_message: dict | None = None) -> tuple[dict, bool]:
        if key is not None and (not isinstance(key, str) or not 1 <= len(key) <= 180):
            raise TelegramAddonError("Invalid idempotency key")
        # Keep the original fingerprint encoding for existing idempotency keys.
        fingerprint_operation = "interactive" if operation == "choices" else operation
        fingerprint = send_request_hash(fingerprint_operation, chat_alias, payload)
        fingerprints = {fingerprint}
        if operation == "choices":
            fingerprints.add(send_request_hash(fingerprint_operation, chat_alias, {**payload, "policy": "per_sender"}))
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            alias_record = db.execute("SELECT * FROM chat_aliases WHERE alias=?",
                               (chat_alias,)).fetchone()
            if alias_record is None:
                raise TelegramAddonError("Unknown chat alias")
            if binding_id is not None and alias_record["binding_id"] != binding_id:
                raise TelegramAddonError("Chat binding changed; retry with current alias")
            binding_id = alias_record["binding_id"]
            if choice_message is not None:
                inbox = self._active_inbox(db, chat_alias)
            scoped_key = f"{binding_id}:{key}" if key else None
            if key:
                old = db.execute("SELECT * FROM sends WHERE scoped_idempotency_key=?",
                                 (scoped_key,)).fetchone()
                if old:
                    if old["request_hash"] not in fingerprints:
                        raise TelegramAddonError("Idempotency key reused with different request")
                    value = self._send_record(old)
                    # An abandoned in_progress record can mean that Telegram
                    # accepted a request before our process crashed.
                    if value["status"] == "in_progress":
                        db.execute("UPDATE sends SET status='unknown',"
                                   "error_code='interrupted_attempt',updated_at=? WHERE id=?",
                                   (now(), value["send_id"]))
                        value["status"] = "unknown"
                        value["error_code"] = "interrupted_attempt"
                    return value, False
            send_id = str(uuid.uuid4())
            db.execute("""INSERT INTO sends
                (id,chat_alias,operation,scoped_idempotency_key,request_hash,
                 status,created_at,updated_at,binding_id,bot_id,chat_id,idempotency_key)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (send_id, chat_alias, operation, scoped_key, fingerprint,
                 "in_progress", now(), now(), binding_id,
                 alias_record["bot_id"], alias_record["chat_id"], key))
            if choice_message is not None:
                self._delete_expired_choice_messages(db)
                if db.execute("SELECT COUNT(*) FROM choice_messages").fetchone()[0] >= MAX_CHOICE_MESSAGES:
                    raise TelegramAddonError("Choice message capacity reached")
                db.execute("""INSERT INTO choice_messages
                    (id,item_type,reference,choices,inbox_id,expires_at)
                    VALUES(?,?,?,?,?,?)""", (send_id, choice_message["item_type"],
                    choice_message["reference"], json.dumps(choice_message["choices"]),
                    inbox["id"], int(time.time()) + choice_message["expires_in_seconds"]))
            row = db.execute("SELECT * FROM sends WHERE id=?", (send_id,)).fetchone()
            return self._send_record(row), True

    @staticmethod
    def _send_record(row) -> dict:
        return {"send_id": row["id"], "chat_alias": row["chat_alias"],
                "binding_id": row["binding_id"], "bot_id": row["bot_id"],
                "chat_id": row["chat_id"], "operation": row["operation"], "status": row["status"],
                "message_ids": json.loads(row["message_ids"]),
                "idempotency_key": row["idempotency_key"],
                "parts_sent": row["parts_sent"],
                "error_code": row["telegram_error_code"] if row["telegram_error_code"] is not None
                              else row["error_code"],
                "error_type": row["error_code"], "description": row["error_description"]}

    def finish_send(self, send_id: str, status: str, ids: list[str],
               error_code: str | None = None, telegram_error_code: int | None = None,
               description: str | None = None) -> dict:
        if status not in {"accepted", "failed", "unknown", "partial"}:
            raise TelegramAddonError("Invalid send status")
        with self.connect() as db:
            db.execute("UPDATE sends SET status=?,message_ids=?,parts_sent=?,error_code=?,telegram_error_code=?,error_description=?,updated_at=? "
                       "WHERE id=?", (status, json.dumps(ids), len(ids), error_code, telegram_error_code, description, now(), send_id))
            row = db.execute("SELECT * FROM sends WHERE id=?", (send_id,)).fetchone()
        return self._send_record(row)

    def recent_sends(self, limit=50) -> list[dict]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise TelegramAddonError("Invalid limit")
        with self.connect() as db:
            return [self._send_record(r) for r in db.execute(
                "SELECT * FROM sends ORDER BY created_at DESC LIMIT ?", (limit,))]

    # Discovery is private Admin state, never a public MCP allowlist.
    def get_update_offset(self, bot_id: str) -> int | None:
        from datetime import timedelta
        with self.connect() as db:
            row = db.execute(
                "SELECT next_offset,last_update_at FROM update_offsets WHERE bot_id=?",
                (bot_id,)).fetchone()
            if row is None:
                return None
            # Telegram may choose a fresh random update_id after a week of inactivity.
            if datetime.fromisoformat(row["last_update_at"]) < datetime.now(timezone.utc) - timedelta(days=7):
                db.execute("DELETE FROM update_offsets WHERE bot_id=?", (bot_id,))
                return None
            return row["next_offset"]

    def record_update(self, bot_id: str, update_id: int, chat: dict | None,
                                text_message: dict | None = None) -> bool:
        """Commit inbox/discovery and offset together; False means backpressure."""
        return self._record_update(bot_id, update_id, chat, text_message, None)[0] != "full"

    def record_callback_update(self, bot_id: str, update_id: int, callback: dict) -> tuple[str, dict | None]:
        return self._record_update(bot_id, update_id, None, None, callback)

    def _record_update(self, bot_id, update_id, chat, text_message, callback) -> tuple[str, dict | None]:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute(
                "SELECT next_offset FROM update_offsets WHERE bot_id=?", (bot_id,)).fetchone()
            if cursor and update_id < cursor["next_offset"]:
                return "duplicate", None
            stamp = now()
            outcome, receipt = "ignored", None
            if callback is not None:
                outcome, receipt = self._store_choice_response(db, bot_id, update_id, callback, stamp)
                if outcome == "full":
                    return outcome, None
            elif text_message and not self._store_text_message(db, bot_id, update_id, text_message, stamp):
                # Commit the overflow marker without settling this update.
                return "full", None
            if chat:
                db.execute("""
                    INSERT INTO discovered_chats
                    (bot_id,chat_id,title,chat_type,source,present,first_seen,last_seen)
                    VALUES(?,?,?,?,?,?,?,?)
                    ON CONFLICT(bot_id,chat_id) DO UPDATE SET
                        title=excluded.title, chat_type=excluded.chat_type,
                        source=excluded.source, present=excluded.present,
                        last_seen=excluded.last_seen
                    """, (bot_id, chat["chat_id"], chat["title"], chat["chat_type"],
                          chat["source"], int(chat["present"]), stamp, stamp))
            db.execute("""
                INSERT INTO update_offsets(bot_id,next_offset,last_update_at)
                VALUES(?,?,?) ON CONFLICT(bot_id) DO UPDATE SET
                    next_offset=excluded.next_offset, last_update_at=excluded.last_update_at
                """, (bot_id, update_id + 1, stamp))
        # A receipt cannot escape until the transaction has committed.
        return outcome, receipt

    @staticmethod
    def _delete_inbox_for_binding(db, binding_id: str) -> int:
        pending = db.execute("""SELECT COUNT(*) FROM inbox_items e
            JOIN inboxes s ON s.id=e.inbox_id WHERE s.binding_id=?""",
            (binding_id,)).fetchone()[0]
        db.execute("DELETE FROM inboxes WHERE binding_id=?", (binding_id,))
        return pending

    def set_inbox_enabled(self, chat_alias: str, expected_binding_id: str,
                    enabled: bool, confirm: bool = False) -> dict:
        if type(enabled) is not bool:
            raise TelegramAddonError("enabled must be a boolean")
        if not enabled and confirm is not True:
            raise TelegramAddonError("Explicit confirmation required; pending items will be discarded")
        discarded = 0
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            alias_record = self._expect_binding(db, chat_alias, expected_binding_id)
            chat_type = alias_record["chat_type"]
            id_pattern = r"[1-9][0-9]{0,19}" if chat_type == "private" else r"-[1-9][0-9]{0,19}"
            if chat_type not in ("private", "group", "supergroup") or not re.fullmatch(id_pattern, alias_record["chat_id"]):
                raise TelegramAddonError("Inbox is available only for private chats and groups")
            # Keep the legacy sender_id column as the chat-wide scope key;
            # actual human callback senders are recorded on inbox items.
            if enabled:
                bot = db.execute("SELECT enabled FROM bots WHERE id=?", (alias_record["bot_id"],)).fetchone()
                if not alias_record["enabled"] or not bot or not bot["enabled"]:
                    raise TelegramAddonError("Chat alias is disabled")
                existing = db.execute("""SELECT * FROM inboxes
                    WHERE bot_id=? AND chat_id=? AND sender_id=?""",
                    (alias_record["bot_id"], alias_record["chat_id"], alias_record["chat_id"])).fetchone()
                if existing:
                    if existing["binding_id"] != alias_record["binding_id"]:
                        raise TelegramAddonError("Detached legacy inbox: delete it through private Admin before enabling")
                else:
                    if db.execute("SELECT COUNT(*) FROM inboxes").fetchone()[0] >= MAX_INBOXES:
                        raise TelegramAddonError("Inbox capacity reached")
                    db.execute("""INSERT INTO inboxes
                        (id,bot_id,chat_id,sender_id,created_at,binding_id)
                        VALUES(?,?,?,?,?,?)""", (uuid.uuid4().hex, alias_record["bot_id"],
                        alias_record["chat_id"], alias_record["chat_id"], int(time.time()), alias_record["binding_id"]))
            else:
                discarded = self._delete_inbox_for_binding(db, alias_record["binding_id"])
        return {**self.get_chat_alias(chat_alias), "discarded_pending": discarded}

    def list_inboxes_for_admin(self) -> dict:
        with self.connect() as db:
            return {"inboxes": [dict(r) for r in db.execute("""
                    SELECT s.*, b.enabled AS bot_enabled,
                        (SELECT COUNT(*) FROM inbox_items e WHERE e.inbox_id=s.id) AS pending
                    FROM inboxes s JOIN bots b ON b.id=s.bot_id ORDER BY s.created_at,s.id
                """)],
                "overflow": [dict(r) for r in db.execute("SELECT * FROM inbox_overflow")],
                "capacity": MAX_PENDING_ITEMS}

    def delete_inbox(self, inbox_id: str) -> dict:
        self._validate_inbox_id(inbox_id)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            pending = db.execute("SELECT COUNT(*) FROM inbox_items WHERE inbox_id=?",
                                 (inbox_id,)).fetchone()[0]
            result = db.execute("DELETE FROM inboxes WHERE id=?", (inbox_id,))
            return {"deleted": bool(result.rowcount), "discarded_pending": pending}

    @staticmethod
    def _validate_inbox_id(inbox_id):
        if not isinstance(inbox_id, str) or not _INBOX_ID.fullmatch(inbox_id):
            raise TelegramAddonError("Inbox unavailable")

    _ACTIVE_INBOXES = """SELECT s.*, d.alias AS chat_alias FROM chat_aliases d
        JOIN inboxes s ON s.binding_id=d.binding_id
            AND s.bot_id=d.bot_id AND s.chat_id=d.chat_id AND s.sender_id=d.chat_id
        JOIN bots b ON b.id=d.bot_id
        WHERE d.chat_type IN ('private','group','supergroup') AND d.enabled=1 AND b.enabled=1
            AND (? IS NULL OR d.alias=?)"""

    @classmethod
    def _active_inbox(cls, db, chat_alias):
        if not isinstance(chat_alias, str):
            raise TelegramAddonError("Inbox unavailable")
        inbox = db.execute(cls._ACTIVE_INBOXES, (chat_alias, chat_alias)).fetchone()
        if not inbox:
            raise TelegramAddonError("Inbox unavailable")
        return inbox

    @staticmethod
    def _store_text_message(db, bot_id, update_id, message, stamp) -> bool:
        if message["chat_type"] != "private" or message["sender_id"] != message["chat_id"]:
            return True
        inbox = db.execute("""SELECT s.id FROM inboxes s JOIN bots b ON b.id=s.bot_id
            JOIN chat_aliases d ON d.binding_id=s.binding_id AND d.bot_id=s.bot_id
                AND d.chat_id=s.chat_id AND d.chat_type='private' AND d.enabled=1
            WHERE s.bot_id=? AND s.chat_id=? AND s.sender_id=? AND b.enabled=1
            AND s.created_at<=?""",
            (bot_id, message["chat_id"], message["sender_id"], message["message_date"])).fetchone()
        if not inbox:
            return True
        if db.execute("""SELECT 1 FROM inbox_items WHERE bot_id=? AND chat_id=? AND message_id=?
                      AND item_type='text'""",
                      (bot_id, message["chat_id"], message["message_id"])).fetchone():
            return True
        if not Store._inbox_has_room(db, bot_id, stamp):
            return False
        db.execute("""INSERT INTO inbox_items
            (id,inbox_id,bot_id,chat_id,sender_id,chat_type,update_id,message_id,
             message_date,item_type,text,received_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (uuid.uuid4().hex, inbox["id"], bot_id, message["chat_id"], message["sender_id"],
             message["chat_type"], update_id, message["message_id"], message["message_date"],
             "text", message["text"], stamp))
        return True

    @staticmethod
    def _inbox_has_room(db, bot_id, stamp):
        if db.execute("SELECT COUNT(*) FROM inbox_items").fetchone()[0] < MAX_PENDING_ITEMS:
            return True
        db.execute("""INSERT INTO inbox_overflow(bot_id,first_at,last_at) VALUES(?,?,?)
            ON CONFLICT(bot_id) DO UPDATE SET last_at=excluded.last_at""",
            (bot_id, stamp, stamp))
        return False

    @staticmethod
    def _store_choice_response(db, bot_id, update_id, callback, stamp):
        # Callback data only selects an existing choice message and choice. Authorization
        # comes from the accepted send, binding and current inbox ID.
        if (not callback.get("choice_message_id")
                or callback["chat_type"] not in ("private", "group", "supergroup")
                or (callback["chat_type"] == "private" and callback["sender_id"] != callback["chat_id"])):
            return "ignored", None
        choice_message = db.execute("""SELECT r.*,l.binding_id,l.bot_id,l.chat_id,l.message_ids,
                d.chat_type FROM choice_messages r
            JOIN sends l ON l.id=r.id
            JOIN chat_aliases d ON d.binding_id=l.binding_id AND d.bot_id=l.bot_id
                AND d.chat_id=l.chat_id AND d.enabled=1 AND d.chat_type IN ('private','group','supergroup')
            JOIN bots b ON b.id=l.bot_id AND b.enabled=1
            WHERE r.id=? AND l.status='accepted' AND l.bot_id=? AND l.chat_id=?
                AND r.expires_at>?""",
            (callback["choice_message_id"], bot_id, callback["chat_id"], int(time.time()))).fetchone()
        if (not choice_message or json.loads(choice_message["message_ids"]) != [str(callback["message_id"])]
                or choice_message["chat_type"] != callback["chat_type"]):
            return "ignored", None
        inbox = db.execute("""SELECT id FROM inboxes
            WHERE bot_id=? AND chat_id=? AND sender_id=? AND binding_id=?""",
            (bot_id, callback["chat_id"], callback["chat_id"], choice_message["binding_id"])).fetchone()
        if not inbox or choice_message["inbox_id"] != inbox["id"]:
            return "ignored", None
        choices = json.loads(choice_message["choices"])
        choice = next((c for c in choices if c["token"] == callback["choice_token"]), None)
        if choice is None:
            return "ignored", None
        if db.execute("""SELECT 1 FROM answered_messages
            WHERE (bot_id=? AND callback_id=?)
                OR choice_message_id=?""",
            (bot_id, callback["callback_id"], choice_message["id"])).fetchone():
            return "duplicate", None
        if db.execute("SELECT 1 FROM inbox_items WHERE bot_id=? AND callback_id=?",
                      (bot_id, callback["callback_id"])).fetchone():
            return "duplicate", None
        if not Store._inbox_has_room(db, bot_id, stamp):
            return "full", None
        db.execute("""INSERT INTO answered_messages(choice_message_id,inbox_id,bot_id,callback_id)
            VALUES(?,?,?,?)""", (choice_message["id"], inbox["id"], bot_id, callback["callback_id"]))
        db.execute("""INSERT INTO inbox_items
            (id,inbox_id,bot_id,chat_id,sender_id,chat_type,update_id,message_id,
             message_date,item_type,text,received_at,callback_id,choice_message_id,binding_id,reference,choice_id)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (uuid.uuid4().hex, inbox["id"], bot_id, callback["chat_id"], callback["sender_id"],
             callback["chat_type"], update_id, callback["message_id"], callback["message_date"],
             choice_message["item_type"], "", stamp, callback["callback_id"], choice_message["id"],
             choice_message["binding_id"], choice_message["reference"], choice["id"]))
        return "accepted", {"label": choice["label"], "received_at": stamp,
                            "chat_id": choice_message["chat_id"], "message_id": callback["message_id"]}

    def read_inbox(self, chat_alias: str | None = None, limit: int = 5,
                   item_type: str | None = None, reference: str | None = None) -> dict:
        if item_type is not None and (not isinstance(item_type, str) or not ITEM_TYPE.fullmatch(item_type)):
            raise TelegramAddonError("Invalid inbox item type")
        if reference is not None and (not isinstance(reference, str) or not 1 <= len(reference) <= 1024):
            raise TelegramAddonError("Invalid inbox reference")
        if type(limit) is not int or not 1 <= limit <= MAX_READ_ITEMS:
            raise TelegramAddonError("Inbox limit must be between 1 and 10")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if chat_alias is not None:
                self._active_inbox(db, chat_alias)
            params = (chat_alias, chat_alias)
            bot_ids = sorted({r["bot_id"] for r in db.execute(self._ACTIVE_INBOXES, params)})
            rows = db.execute(f"""WITH active AS ({self._ACTIVE_INBOXES})
                SELECT e.id,e.item_type,e.bot_id,e.chat_id,e.sender_id,e.chat_type,
                e.update_id,e.message_id,e.message_date,e.text,e.received_at,
                e.callback_id,e.choice_message_id,e.binding_id,e.reference,e.choice_id,a.chat_alias
                FROM inbox_items e JOIN active a ON a.id=e.inbox_id
                WHERE (? IS NULL OR e.item_type=?) AND (? IS NULL OR e.reference=?)
                ORDER BY e.rowid LIMIT ?""",
                (*params, item_type, item_type, reference, reference, limit + 1)).fetchall()
            items = []
            for row in rows[:limit]:
                item = {k: v for k, v in dict(row).items() if v is not None}
                if item["item_type"] != "text":
                    item.pop("text")
                items.append(item)
            return {"bot_ids": bot_ids, "items": items, "more": len(rows) > limit}

    def ack_inbox(self, chat_alias: str | None = None, item_ids: list[str] | None = None) -> dict:
        if (not isinstance(item_ids, list) or not 1 <= len(item_ids) <= MAX_READ_ITEMS
                or any(not isinstance(i, str) or not _INBOX_ID.fullmatch(i) for i in item_ids)
                or len(set(item_ids)) != len(item_ids)):
            raise TelegramAddonError("Provide 1-10 distinct inbox item IDs")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if chat_alias is not None:
                self._active_inbox(db, chat_alias)
            acknowledged = []
            not_pending = []
            for item_id in item_ids:
                result = db.execute(f"""DELETE FROM inbox_items WHERE id=? AND inbox_id IN
                    (SELECT id FROM ({self._ACTIVE_INBOXES}))""",
                    (item_id, chat_alias, chat_alias))
                (acknowledged if result.rowcount else not_pending).append(item_id)
            return {"acknowledged": acknowledged, "not_pending": not_pending}


    def add_inbox_webhook(self, chat_alias: str, webhook_url: str,
                          item_type: str | None = None,
                          repeat_interval_seconds: int = 60) -> dict:
        if item_type is not None and (not isinstance(item_type, str) or not ITEM_TYPE.fullmatch(item_type)):
            raise TelegramAddonError("Invalid inbox item type")
        if type(repeat_interval_seconds) is not int or not 5 <= repeat_interval_seconds <= 86400:
            raise TelegramAddonError("Webhook repeat interval must be 5-86400 seconds")
        if (not isinstance(webhook_url, str) or not 1 <= len(webhook_url) <= 2048
                or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in webhook_url)):
            raise TelegramAddonError("Invalid webhook URL")
        try:
            url = urlsplit(webhook_url)
            if (url.scheme not in ("http", "https") or not url.hostname
                    or url.username is not None or url.password is not None
                    or url.fragment or "\\" in webhook_url
                    or (url.port is not None and not 1 <= url.port <= 65535)):
                raise ValueError()
        except ValueError:
            raise TelegramAddonError("Webhook URL must be HTTP(S), without userinfo or fragment") from None
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            inbox = self._active_inbox(db, chat_alias)
            existing = db.execute("""SELECT id FROM inbox_webhooks
                WHERE inbox_id=? AND item_type IS ? AND webhook_url=?""",
                (inbox["id"], item_type, webhook_url)).fetchone()
            if existing:
                webhook_id = existing["id"]
                db.execute("UPDATE inbox_webhooks SET repeat_interval_seconds=? WHERE id=?",
                           (repeat_interval_seconds, webhook_id))
            else:
                if db.execute("SELECT COUNT(*) FROM inbox_webhooks").fetchone()[0] >= MAX_INBOX_WEBHOOKS:
                    raise TelegramAddonError("Inbox webhook capacity reached")
                webhook_id = uuid.uuid4().hex
                db.execute("""INSERT INTO inbox_webhooks
                    (id,inbox_id,item_type,webhook_url,repeat_interval_seconds,created_at)
                    VALUES(?,?,?,?,?,?)""",
                    (webhook_id, inbox["id"], item_type, webhook_url, repeat_interval_seconds, now()))
            return {"webhook_id": webhook_id, "chat_alias": chat_alias, "item_type": item_type,
                    "webhook_url": webhook_url, "repeat_interval_seconds": repeat_interval_seconds}

    def list_inbox_webhooks(self, chat_alias: str | None = None) -> list[dict]:
        # Include suspended inboxes for inspection/removal. Pending is true only
        # while the original inbox binding is active and contains matching work.
        if chat_alias is not None and (not isinstance(chat_alias, str) or not CHAT_ALIAS.fullmatch(chat_alias)):
            raise TelegramAddonError("Invalid chat alias")
        with closing(self.connect()) as db:
            rows = db.execute(f"""WITH active AS ({self._ACTIVE_INBOXES})
                SELECT w.id AS webhook_id,d.alias AS chat_alias,w.item_type,w.webhook_url,
                    w.repeat_interval_seconds,w.created_at,a.id IS NOT NULL AS active,
                    a.id IS NOT NULL AND EXISTS(
                        SELECT 1 FROM inbox_items i WHERE i.inbox_id=w.inbox_id
                        AND (w.item_type IS NULL OR i.item_type=w.item_type)) AS pending
                FROM inbox_webhooks w JOIN inboxes s ON s.id=w.inbox_id
                JOIN chat_aliases d ON d.binding_id=s.binding_id
                LEFT JOIN active a ON a.id=s.id
                WHERE (? IS NULL OR d.alias=?) ORDER BY w.created_at,w.id""",
                (None,None,chat_alias,chat_alias)).fetchall()
            return [{**dict(row), "active": bool(row["active"]), "pending": bool(row["pending"])}
                    for row in rows]

    def remove_inbox_webhook(self, webhook_id: str) -> dict:
        if not isinstance(webhook_id, str) or not _INBOX_ID.fullmatch(webhook_id):
            raise TelegramAddonError("Invalid webhook ID")
        with closing(self.connect()) as db, db:
            result = db.execute("DELETE FROM inbox_webhooks WHERE id=?", (webhook_id,))
            return {"webhook_id": webhook_id, "removed": bool(result.rowcount)}

    def discovered_chats(self) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("""
                SELECT c.*, b.username AS bot_username, b.label AS bot_label,
                       b.enabled AS bot_enabled
                FROM discovered_chats c JOIN bots b ON b.id=c.bot_id
                LEFT JOIN chat_aliases d ON d.bot_id=c.bot_id AND d.chat_id=c.chat_id
                WHERE d.alias IS NULL
                ORDER BY c.ignored ASC, c.last_seen DESC LIMIT 200
            """).fetchall()
            return [{
                "bot_id": row["bot_id"], "bot_username": row["bot_username"],
                "bot_label": row["bot_label"], "bot_enabled": bool(row["bot_enabled"]),
                "chat_id": row["chat_id"], "title": row["title"],
                "chat_type": row["chat_type"], "source": row["source"],
                "present": bool(row["present"]), "ignored": bool(row["ignored"]),
                "first_seen": row["first_seen"], "last_seen": row["last_seen"],
            } for row in rows]

    def discovered_chat(self, bot_id: str, chat_id: str) -> dict:
        for row in self.discovered_chats():
            if row["bot_id"] == bot_id and row["chat_id"] == chat_id:
                return row
        raise TelegramAddonError("Discovered chat is not available")

    def set_discovered_ignored(self, bot_id: str, chat_id: str, ignored: bool) -> dict:
        if type(ignored) is not bool:
            raise TelegramAddonError("ignored must be boolean")
        with self.connect() as db:
            result = db.execute(
                "UPDATE discovered_chats SET ignored=? WHERE bot_id=? AND chat_id=?",
                (int(ignored), bot_id, chat_id))
            if not result.rowcount:
                raise TelegramAddonError("Unknown discovered chat")
        return {"bot_id": bot_id, "chat_id": chat_id, "ignored": ignored}
