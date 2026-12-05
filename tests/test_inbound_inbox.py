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
        self.webhook_checks = 0
        self.poll_timeouts = []

    def call(self, token, method, payload=None):
        if method == "getWebhookInfo":
            self.webhook_checks += 1
            return {"url": self.webhook}
        if method == "getUpdates":
            self.poll_timeouts.append(payload["timeout"])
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
        self.store.add_destination("test", "101", "123", "Test", "private")
        self.store.add_destination("other", "101", "124", "Other", "private")
        self.api = FakeAPI()
        self.receiver = ChatDiscovery(TelegramDelivery(self.store, self.api))

    def grant(self, destination="test"):
        route = self.store.get_destination(destination)
        self.store.set_inbound(destination, route["binding_id"], True)
        return destination

    def poll(self, *updates):
        self.api.updates = list(updates)
        self.receiver.poll_once()

    def events(self, scope):
        return self.store.read_inbox(scope)["events"]

    def test_opt_in_and_exact_identity(self):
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
        other = self.grant("other")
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
        old_id = self.store.inbox_admin()["scopes"][0]["id"]
        binding = self.store.get_destination(scope)["binding_id"]
        self.assertEqual(1, self.store.set_inbound(scope, binding, False, True)["discarded_pending"])
        with self.assertRaises(DeliveryError):
            self.events(scope)
        with self.assertRaises(DeliveryError):
            self.store.ack_inbox(scope, ["a" * 32])
        replacement = self.grant()
        self.assertNotEqual(old_id, self.store.inbox_admin()["scopes"][0]["id"])
        with self.assertRaises(DeliveryError):
            self.events(old_id)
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
        with self.store.connect() as db:
            db.execute("INSERT INTO summaries VALUES(?,?,?,?,?,?)",
                       ("test", "k", "55", "hash", 0, "2026-11-15"))
        delivery, _ = self.store.begin("test", "send", {"text": "hello"}, "key")
        self.poll(update(1))
        with self.store.connect() as db:
            db.execute("DROP TABLE inbox_events")
            db.execute("DROP TABLE inbox_scopes")
            db.execute("DROP TABLE inbox_overflow")
        restored = Store(self.path, self.key)
        self.assertEqual("fake-token", restored.bot_token("101"))
        self.assertEqual(2, restored.discovery_offset("101"))
        with restored.connect() as db:
            self.assertEqual("55", db.execute("SELECT message_id FROM summaries WHERE destination=?", ("test",)).fetchone()[0])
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
                    url = "/internal/destinations/test/inbound"
                    headers = {"Authorization": "Bearer " + "x" * 48}
                    binding = self.store.get_destination("test")["binding_id"]
                    data = {"expected_binding_id": binding, "enabled": True}
                    self.assertEqual(401, (await client.put(url, json=data)).status_code)
                    self.assertEqual(400, (await client.put(url, headers=headers,
                        json={**data, "expected_binding_id": "stale"})).status_code)
                    granted = await client.put(url, json=data, headers=headers)
                    self.assertEqual(200, granted.status_code, granted.text)
                    self.assertTrue(granted.json()["inbound_enabled"])
                    scope_id = self.store.inbox_admin()["scopes"][0]["id"]
                    self.assertNotIn(scope_id, granted.text)
                    self.assertEqual(405, (await client.post("/internal/inbox/scopes",
                        headers=headers, json={"bot_id":"101","chat_id":"123","sender_id":"123"})).status_code)
                    listed = await app.list_destinations()
                    self.assertEqual({"other":False,"test":True},
                        {d["slug"]:d["inbound_enabled"] for d in listed["destinations"]})
                    self.poll(update(1))
                    impact = await client.get("/internal/destinations/test/impact", headers=headers)
                    self.assertEqual(1, impact.json()["inbound_pending"])
                    off = {**data, "enabled": False}
                    self.assertEqual(400, (await client.put(url, headers=headers, json=off)).status_code)
                    result = await client.put(url, headers=headers, json={**off, "confirm": True})
                    self.assertEqual(200, result.status_code)
                    self.assertEqual(1, result.json()["discarded_pending"])
                    self.assertFalse(result.json()["inbound_enabled"])
        asyncio.run(exercise())

    def test_rebind_delete_recreate_does_not_inherit_inbound(self):
        destination = self.grant()
        self.poll(update(1))
        old = self.store.get_destination(destination)
        event_id = self.events(destination)[0]["id"]
        self.store.record_discovery_update("101", 2, {"chat_id":"125", "chat_type":"private",
            "title":"New", "source":"command", "present":True})
        moved = self.store.rebind_destination(destination, old["binding_id"], "101", "125",
                                                "private", "New")
        self.assertEqual(1, moved["discarded_pending"])
        self.assertFalse(moved["inbound_enabled"])
        with self.assertRaises(DeliveryError):
            self.events(destination)
        with self.assertRaises(DeliveryError):
            self.store.set_inbound(destination, old["binding_id"], True)
        self.grant()
        self.assertEqual([], self.events(destination))
        self.assertEqual([event_id], self.store.ack_inbox(destination, [event_id])["not_pending"])
        self.poll(update(3), update(4, sender=125, chat=125))
        self.assertEqual([4], [e["update_id"] for e in self.events(destination)])
        self.assertEqual(1, self.store.delete_destination(destination, moved["binding_id"])["discarded_pending"])
        self.store.add_destination(destination, "101", "123", "Original", "private")
        self.assertFalse(self.store.get_destination(destination)["inbound_enabled"])
        self.grant()
        self.assertEqual([], self.events(destination))
        self.assertEqual([event_id], self.store.ack_inbox(destination, [event_id])["not_pending"])

    def test_disabled_destination_suspends_inbound_and_read_ack(self):
        destination = self.grant()
        self.poll(update(1))
        event = self.events(destination)[0]
        self.store.set_destination(destination, False)
        self.assertTrue(self.store.get_destination(destination)["inbound_enabled"])
        with self.assertRaises(DeliveryError):
            self.events(destination)
        with self.assertRaises(DeliveryError):
            self.store.ack_inbox(destination, [event["id"]])
        self.poll(update(2))
        self.store.set_destination(destination, True)
        self.assertEqual([event], self.events(destination))

    def test_groups_and_channels_remain_outbound_only(self):
        for kind, chat in (("group", "-10"), ("supergroup", "-20"), ("channel", "-30")):
            route = self.store.add_destination(kind, "101", chat, kind, kind)
            self.assertFalse(route["inbound_enabled"])
            with self.assertRaises(DeliveryError):
                self.store.set_inbound(kind, route["binding_id"], True)
            with self.assertRaises(DeliveryError):
                self.store.read_inbox(kind)
            with self.assertRaises(DeliveryError):
                self.store.ack_inbox(kind, ["a"*32])

    def test_global_access_excludes_suspended_detached_and_revoked(self):
        first = self.grant()
        other = self.grant("other")
        self.store.add_bot("202", "second_bot", "Second", "fake-token-2")
        third = self.store.add_destination("third", "202", "125", "Third", "private")
        self.store.set_inbound("third", third["binding_id"], True)
        self.api.updates = [update(1), update(2, sender=124, chat=124)]
        self.receiver.poll_bot(next(b for b in self.store.list_bots() if b["id"] == "101"))
        self.store.record_discovery_update("202", 1, None, {
            "chat_id": "125", "chat_type": "private", "sender_id": "125",
            "message_id": 1, "message_date": int(time.time()), "text": "third"})
        ids = [e["id"] for e in self.store.read_inbox()["events"]]
        self.assertEqual(3, len(ids))
        self.store.set_destination(first, False)
        self.store.set_bot("202", False)
        # Simulate a detached legacy scope with retained pending data.
        with self.store.connect() as db:
            db.execute("UPDATE inbox_scopes SET binding_id=NULL WHERE chat_id='124'")
        self.assertEqual([], self.store.read_inbox()["events"])
        self.assertEqual([], self.store.read_inbox()["bot_ids"])
        self.assertEqual({"settled": [], "not_pending": ids}, self.store.ack_inbox(event_ids=ids))
        for dest in (first, other, "third", "missing", ""):
            with self.assertRaises(DeliveryError):
                self.store.read_inbox(dest)
            with self.assertRaises(DeliveryError):
                self.store.ack_inbox(dest, ids)
        self.store.set_destination(first, True)
        self.store.set_bot("202", True)
        self.assertEqual([ids[0], ids[2]], [e["id"] for e in self.store.read_inbox()["events"]])
        binding = self.store.get_destination(first)["binding_id"]
        self.store.set_inbound(first, binding, False, True)
        self.store.set_inbound(first, binding, True)
        self.assertEqual({"settled": [ids[2]], "not_pending": ids[:2]}, self.store.ack_inbox(event_ids=ids))
        self.assertEqual([], self.store.read_inbox()["events"])

    def test_global_ack_validation_and_transaction_rollback(self):
        self.grant()
        self.grant("other")
        self.poll(update(1), update(2, sender=124, chat=124))
        ids = [e["id"] for e in self.store.read_inbox()["events"]]
        for invalid in (None, [], [ids[0], ids[0]], ["invalid"], ["a"*32]*11):
            with self.assertRaises(DeliveryError):
                self.store.ack_inbox(event_ids=invalid)
        for args in ({"event_type": ""}, {"context": ""}, {"limit": 0}, {"limit": 11}):
            with self.assertRaises(DeliveryError):
                self.store.read_inbox(**args)
        with self.store.connect() as db:
            db.execute("""CREATE TRIGGER fail_ack BEFORE DELETE ON inbox_events
                WHEN OLD.chat_id='124' BEGIN SELECT RAISE(ABORT,'test'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.ack_inbox(event_ids=ids)
        self.assertEqual(ids, [e["id"] for e in self.store.read_inbox()["events"]])
        with self.store.connect() as db:
            db.execute("DROP TRIGGER fail_ack")
        self.assertEqual(ids, self.store.ack_inbox(event_ids=ids)["settled"])

    def test_long_poll_startup_conflict_recovery_and_resume(self):
        scope = self.grant()
        self.assertTrue(self.receiver.poll_once())  # empty is healthy
        self.poll(update(1))
        self.assertEqual(1, self.api.webhook_checks)
        self.assertEqual([30, 30], self.api.poll_timeouts)
        self.assertEqual(2, self.store.discovery_offset("101"))

        self.api.failure = BotApiError("telegram_http_500")
        self.assertFalse(self.receiver.poll_once())
        self.assertEqual(1, self.api.webhook_checks)
        self.api.failure = BotApiError("telegram_http_409")
        self.assertFalse(self.receiver.poll_once())
        self.assertEqual("receiver_conflict", self.receiver.states["101"]["state"])
        self.assertEqual(1, self.api.webhook_checks)

        self.api.webhook = "https://example.invalid"
        self.assertFalse(self.receiver.poll_once())
        self.assertEqual("webhook_conflict", self.receiver.states["101"]["state"])
        self.assertEqual(2, self.api.webhook_checks)
        self.assertEqual(4, len(self.api.poll_timeouts))
        self.api.failure = None
        self.api.webhook = ""
        self.api.updates = [update(1), update(2)]
        self.assertTrue(self.receiver.poll_once())
        self.assertEqual(3, self.api.webhook_checks)
        self.assertEqual([1, 2], [e["update_id"] for e in self.events(scope)])

        self.store.set_bot("101", False)
        self.assertFalse(self.receiver.poll_once())
        self.store.set_bot("101", True)
        self.api.updates = []
        self.assertTrue(self.receiver.poll_once())
        self.assertEqual(4, self.api.webhook_checks)
        self.assertFalse(self.receiver.poll_once(lambda: False))
        self.assertEqual(6, len(self.api.poll_timeouts))
        self.assertTrue(self.receiver.poll_once(lambda: True))
        self.assertEqual(5, self.api.webhook_checks)

    def test_gate_checked_between_sequential_bots(self):
        self.store.add_bot("202", "second_bot", "Second", "fake-token-2")
        checks = iter([True, True, False])
        self.assertFalse(self.receiver.poll_once(lambda: next(checks)))
        self.assertEqual(1, len(self.api.poll_timeouts))
        self.assertEqual(1, self.api.webhook_checks)
        self.assertTrue(self.receiver.poll_once(lambda: True))
        self.assertEqual(3, len(self.api.poll_timeouts))
        self.assertEqual(3, self.api.webhook_checks)

    def test_full_inbox_requests_backoff_and_keeps_offset(self):
        scope = self.grant()
        self.api.updates = [update(1), update(2)]
        with patch("telegram_service.store.INBOX_CAPACITY", 1):
            self.assertFalse(self.receiver.poll_once())
            self.assertEqual("inbox_full", self.receiver.states["101"]["state"])
            self.assertEqual(2, self.store.discovery_offset("101"))
            self.store.ack_inbox(scope, [self.events(scope)[0]["id"]])
            self.assertTrue(self.receiver.poll_once())
            self.assertEqual([2], [e["update_id"] for e in self.events(scope)])
        self.assertEqual(1, self.api.webhook_checks)

    def test_poll_loop_sleeps_only_after_unsuccessful_rounds(self):
        from unittest.mock import AsyncMock, Mock
        receiver = Mock()
        # Two successes (including empty batches), three retry paths, then cancellation.
        worker = AsyncMock(side_effect=[True, True, False, RuntimeError("private"), False,
                                        asyncio.CancelledError()])
        sleep = AsyncMock()
        async def exercise():
            with patch.object(app, "discovery_receiver", return_value=receiver), patch.object(
                    app.asyncio, "to_thread", worker), patch.object(app.asyncio, "sleep", sleep):
                with self.assertRaises(asyncio.CancelledError):
                    await app.poll_discovery_loop()
        asyncio.run(exercise())
        self.assertEqual(6, worker.await_count)
        self.assertEqual([((5,), {})] * 3, sleep.await_args_list)
        for call in worker.await_args_list:
            self.assertEqual((receiver.poll_once, app._discovery_gate_open), call.args)
