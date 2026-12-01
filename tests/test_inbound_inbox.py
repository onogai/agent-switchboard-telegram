"""T1 inbox: fake transport, real isolated SQLite and private administration."""
import asyncio
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from cryptography.fernet import Fernet

import telegram_service.app as app
from telegram_service.bot_api import BotApiError
from telegram_service.discovery import ChatDiscovery
from telegram_service.service import TelegramDelivery
from telegram_service.store import DeliveryError, Store


def update(number, sender=123, chat=123, text="Hello", **extra):
    return {"update_id": number, "message": {
        "message_id": number, "date": int(time.time()),
        "chat": {"id": chat, "type": "private" if chat > 0 else "group"},
        "from": {"id": sender, "is_bot": False}, "text": text, **extra}}


class FakeAPI:
    def __init__(self):
        self.updates = []
        self.offsets = []
        self.webhook = ""
        self.failure = None

    def call(self, token, method, payload=None):
        if method == "getWebhookInfo":
            return {"url": self.webhook}
        if method == "getUpdates":
            self.offsets.append(payload.get("offset"))
            if self.failure:
                raise self.failure
            return self.updates
        raise AssertionError(method)


class InboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "inbox.sqlite"
        self.key = Fernet.generate_key().decode()
        self.store = Store(self.path, self.key)
        self.store.add_bot("101", "test_bot", "Test", "fake-token")
        self.api = FakeAPI()
        self.receiver = ChatDiscovery(TelegramDelivery(self.store, self.api))

    def grant(self, sender="123", chat="123"):
        return self.store.grant_inbox("101", chat, sender)["id"]

    def poll(self, *updates):
        self.api.updates = list(updates)
        self.receiver.poll_once()

    def events(self, scope):
        return self.store.read_inbox(scope)["events"]

    def test_opt_in_and_exact_identity(self):
        self.store.add_destination("test", "101", "123", "Test", "private")
        self.poll(update(1))
        self.assertEqual([], self.store.inbox_admin()["scopes"])
        scope = self.grant()
        self.poll(update(2, sender=124), update(3, chat=-100),
                  update(4, text="/register"), update(5, text="/register@test_bot"),
                  update(6, **{"from": {"id": 123, "is_bot": True}}),
                  update(7, sender_chat={"id": -100}), update(8, via_bot={"id": 55}),
                  {"update_id": 9, "edited_message": update(9)["message"]},
                  {"update_id": 10, "channel_post": update(10)["message"]},
                  update(11, text="ordinary <text>"))
        rows = self.events(scope)
        self.assertEqual(1, len(rows))
        self.assertEqual(("101", "123", "123", 11, 11, "text", "ordinary <text>"),
                         tuple(rows[0][k] for k in ("bot_id", "chat_id", "sender_id",
                               "update_id", "message_id", "event_type", "text")))
        self.assertNotIn("fake-token", str(rows))
        self.assertEqual(12, self.store.discovery_offset("101"))

    def test_batch_recovery_restart_and_scoped_ack(self):
        scope = self.grant()
        other = self.grant("124", "124")
        self.poll(update(1), update(2), update(3, sender=124, chat=124))
        batch = self.store.read_inbox(scope, 1)
        self.assertTrue(batch["more"])
        first = batch["events"][0]
        reopened = Store(self.path, self.key)
        self.assertEqual(batch, reopened.read_inbox(scope, 1))
        other_id = reopened.read_inbox(other)["events"][0]["id"]
        result = reopened.ack_inbox(scope, [first["id"], other_id])
        self.assertEqual({"settled": [first["id"]], "not_pending": [other_id]}, result)
        self.assertEqual({"settled": [], "not_pending": [first["id"]]},
                         reopened.ack_inbox(scope, [first["id"]]))
        self.assertEqual(1, len(reopened.read_inbox(other)["events"]))
        self.poll(update(1), update(2), update(3, sender=124, chat=124))
        self.assertEqual(1, len(self.events(scope)))
        self.assertEqual(4, self.api.offsets[-1])

    def test_bot_disable_suspends_polling_and_resumes_retained_backlog(self):
        scope = self.grant()
        self.poll(update(1))
        first = self.events(scope)[0]
        self.store.set_bot("101", False)
        with self.assertRaises(DeliveryError):
            self.events(scope)
        with self.assertRaises(DeliveryError):
            self.store.ack_inbox(scope, [first["id"]])

        # The normal loop skips disabled bots. Telegram retains the batch
        # until the receiver requests a higher offset.
        self.poll(update(2), update(3, sender=124))
        self.receiver.poll_once()
        self.assertEqual([None], self.api.offsets)
        self.assertEqual(2, self.store.discovery_offset("101"))
        self.assertEqual(1, self.store.inbox_admin()["scopes"][0]["pending"])

        self.store.set_bot("101", True)
        self.receiver.poll_once()
        self.assertEqual([None, 2], self.api.offsets)
        rows = self.events(scope)
        self.assertEqual([1, 2], [row["update_id"] for row in rows])
        self.assertEqual(first["id"], rows[0]["id"])
        self.assertEqual(4, self.store.discovery_offset("101"))
        self.receiver.poll_once()  # replay the retained response
        self.assertEqual(rows, self.events(scope))
        self.assertEqual([None, 2, 4], self.api.offsets)

    def test_revocation_invalidates_scope_and_discards_pending(self):
        scope = self.grant()
        self.poll(update(1))
        self.assertEqual(1, self.store.revoke_inbox(scope)["discarded_pending"])
        with self.assertRaises(DeliveryError):
            self.events(scope)
        with self.assertRaises(DeliveryError):
            self.store.ack_inbox(scope, ["a" * 32])
        replacement = self.grant()
        self.assertNotEqual(scope, replacement)
        self.assertEqual([], self.events(replacement))
        self.poll(update(2))
        self.assertEqual(1, len(self.events(replacement)))

    def test_atomic_offset_rollback_and_retry(self):
        scope = self.grant()
        self.poll(update(1))
        with self.store.connect() as db:
            db.execute("""CREATE TRIGGER fail_offset BEFORE UPDATE ON discovery_offsets
                       WHEN NEW.next_offset=3 BEGIN SELECT RAISE(ABORT,'test'); END""")
        self.poll(update(2), update(3))
        self.assertEqual("error", self.receiver.states["101"]["state"])
        self.assertEqual(2, self.store.discovery_offset("101"))
        self.assertEqual([1], [r["update_id"] for r in self.events(scope)])
        with self.store.connect() as db:
            db.execute("DROP TRIGGER fail_offset")
        self.poll(update(2), update(2), update(3))
        self.assertEqual([1, 2, 3], [r["update_id"] for r in self.events(scope)])
        self.assertEqual(4, self.store.discovery_offset("101"))

    def test_capacity_does_not_advance_or_evict(self):
        scope = self.grant()
        with patch("telegram_service.store.INBOX_CAPACITY", 1):
            self.poll(update(1), update(2), update(3))
            self.assertEqual("inbox_full", self.receiver.states["101"]["state"])
            self.assertEqual(2, self.store.discovery_offset("101"))
            self.assertEqual(1, len(self.store.inbox_admin()["overflow"]))
            self.store.ack_inbox(scope, [self.events(scope)[0]["id"]])
            self.poll(update(2), update(3))
            self.assertEqual(3, self.store.discovery_offset("101"))
            self.assertEqual([2], [r["update_id"] for r in self.events(scope)])
        self.assertEqual(1, len(Store(self.path, self.key).inbox_admin()["overflow"]))

    def test_conflicts_and_invalid_input(self):
        scope = self.grant()
        self.api.webhook = "https://example.invalid"
        self.poll(update(1))
        self.assertEqual("webhook_conflict", self.receiver.states["101"]["state"])
        self.assertIsNone(self.store.discovery_offset("101"))
        self.api.webhook = ""
        self.api.failure = BotApiError("telegram_http_409")
        self.poll(update(1))
        self.assertEqual("receiver_conflict", self.receiver.states["101"]["state"])
        self.api.failure = None
        self.poll(update(1), {"update_id": "bad"})
        self.assertEqual([], self.events(scope))
        self.assertIsNone(self.store.discovery_offset("101"))
        self.poll(update(1, text="a" * 4097), update(2, text="😀" * 2049))
        self.assertEqual([], self.events(scope))
        for limit in (0, 11, True):
            with self.assertRaises(DeliveryError):
                self.store.read_inbox(scope, limit)
        with self.assertRaises(DeliveryError):
            self.store.ack_inbox(scope, [])
        with self.assertRaises(DeliveryError):
            self.events("a" * 32)

    def test_additive_migration_defaults_off(self):
        self.store.add_destination("test", "101", "123", "Test", "private")
        self.store.save_summary("test", "k", "55", "hash", False)
        delivery, _ = self.store.begin("test", "send", {"text": "hello"}, "key")
        self.poll(update(1))
        with self.store.connect() as db:
            db.execute("DROP TABLE inbox_events")
            db.execute("DROP TABLE inbox_scopes")
            db.execute("DROP TABLE inbox_overflow")
        restored = Store(self.path, self.key)
        self.assertEqual("fake-token", restored.bot_token("101"))
        self.assertEqual(2, restored.discovery_offset("101"))
        self.assertEqual("55", restored.summary("test", "k")["message_id"])
        self.assertEqual(delivery["delivery_id"], restored.recent()[0]["delivery_id"])
        self.assertEqual("123", restored.get_destination("test")["chat_id"])
        self.assertEqual([], restored.inbox_admin()["scopes"])

    def test_mcp_empty_error_and_gate(self):
        scope = self.grant()
        with patch.object(app, "_service", self.receiver.service), patch.object(
                app, "_discovery", self.receiver), patch.dict(os.environ, {
                    "TELEGRAM_DISCOVERY_ENABLED": "1", "TELEGRAM_DISCOVERY_GATE_FILE": ""}):
            self.assertEqual("receiver_unavailable",
                             asyncio.run(app.telegram_inbox_read(scope))["status"])
            self.poll()
            empty = asyncio.run(app.telegram_inbox_read(scope))
            self.assertEqual(("ok", []), (empty["status"], empty["events"]))
            self.api.failure = BotApiError("telegram_http_409")
            self.poll()
            self.assertEqual("receiver_unavailable",
                             asyncio.run(app.telegram_inbox_read(scope))["status"])
            with patch.object(self.store, "read_inbox", side_effect=sqlite3.OperationalError("secret")):
                with self.assertRaisesRegex(DeliveryError, "storage unavailable"):
                    asyncio.run(app.telegram_inbox_read(scope))
            with patch.dict(os.environ, {"TELEGRAM_DISCOVERY_GATE_FILE": str(self.path) + ".absent"}):
                self.assertEqual("disabled", asyncio.run(app.telegram_inbox_read(scope))["receiver"]["state"])

    def test_private_admin_routes(self):
        async def exercise():
            with patch.object(app, "_service", self.receiver.service), patch.dict(
                    os.environ, {"TELEGRAM_ADMIN_TOKEN": "x" * 48}):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app),
                                             base_url="http://test") as client:
                    url = "/internal/inbox/scopes"
                    headers = {"Authorization": "Bearer " + "x" * 48}
                    data = {"bot_id": "101", "chat_id": "123", "sender_id": "123"}
                    self.assertEqual(401, (await client.get(url)).status_code)
                    self.assertEqual(401, (await client.post(url, json=data)).status_code)
                    granted = await client.post(url, json=data, headers=headers)
                    self.assertEqual(200, granted.status_code, granted.text)
                    scope = granted.json()["id"]
                    self.assertEqual(scope, (await client.get(url, headers=headers)).json()["scopes"][0]["id"])
                    revoke = url + "/" + scope + "/revoke"
                    self.assertEqual(401, (await client.post(revoke, json={"confirm": True})).status_code)
                    self.assertEqual(400, (await client.post(revoke, headers=headers, json={})).status_code)
                    self.assertTrue((await client.post(revoke, headers=headers, json={"confirm": True})).json()["revoked"])
        asyncio.run(exercise())
