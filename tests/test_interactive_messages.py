"""T2 interactive transport: real SQLite, fake Telegram, no production traffic."""
import asyncio
import sqlite3
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet

import telegram_service.app as app
from telegram_service.bot_api import BotApiError
from telegram_service.discovery import ChatDiscovery, parse_callback_update
from telegram_service.service import TelegramDelivery
from telegram_service.store import DeliveryError, Store


class FakeAPI:
    def __init__(self):
        self.messages = []
        self.updates = []
        self.answers = []
        self.offsets = []
        self.send_failure = None
        self.answer_failure = None
        self.edits = []
        self.edit_failures = {}
        self.edit_hook = None

    def call(self, token, method, payload=None):
        if method == "sendMessage":
            self.messages.append(payload)
            if self.send_failure:
                raise self.send_failure
            return {"message_id": len(self.messages), "chat": {"id": int(payload["chat_id"])}}
        if method == "getWebhookInfo":
            return {"url": ""}
        if method == "getUpdates":
            self.offsets.append(payload.get("offset"))
            self.assert_callbacks_enabled = "callback_query" in payload["allowed_updates"]
            return self.updates
        if method == "answerCallbackQuery":
            self.answers.append(payload)
            if self.answer_failure:
                raise self.answer_failure
            return True
        if method in ("editMessageText", "editMessageReplyMarkup"):
            self.edits.append((method, payload))
            if self.edit_hook:
                self.edit_hook(method, payload)
            if method in self.edit_failures:
                raise self.edit_failures[method]
            return True
        raise AssertionError(method)


class InteractiveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "telegram.sqlite"
        self.key = Fernet.generate_key().decode()
        self.store = Store(self.path, self.key)
        self.store.add_bot("101", "test_bot", "Test", "fake-token")
        self.scope = "first"
        self.other = "other"
        for destination, chat in ((self.scope, "123"), (self.other, "124")):
            route = self.store.add_destination(destination, "101", chat, destination, "private")
            self.store.set_inbound(destination, route["binding_id"], True)
        self.store.add_destination("group", "101", "-100", "Group", "supergroup")
        self.scope_id = next(s["id"] for s in self.store.inbox_admin()["scopes"] if s["chat_id"] == "123")
        self.api = FakeAPI()
        self.service = TelegramDelivery(self.store, self.api)
        self.receiver = ChatDiscovery(self.service)

    def send(self, key="key", **overrides):
        args = dict(destination=self.scope, text="Choose", event_type="approval",
                    context="proposal:42", choices=[{"id": "yes", "label": "Approve"},
                    {"id": "no", "label": "Reject"}],
                    idempotency_key=key)
        return self.service.send_interactive(**{**args, **overrides})

    def callback(self, update_id, message_id=1, sender=123, choice=0, **overrides):
        sent = self.api.messages[message_id-1]
        buttons = [b for row in sent["reply_markup"]["inline_keyboard"] for b in row]
        data = buttons[choice]["callback_data"]
        query = {"id": f"q{update_id}", "from": {"id": sender, "is_bot": False},
                 "data": data, "message": {"message_id": message_id,
                 "date": int(time.time()), "chat": {"id": int(sent["chat_id"]), "type": "private"},
                 **({"text": sent["text"]} if "parse_mode" not in sent else {})}}
        return {"update_id": update_id, "callback_query": {**query, **overrides}}

    def poll(self, *updates):
        self.api.updates = list(updates)
        self.receiver.poll_once()

    def read(self, scope=None, kind="approval", **kw):
        return self.store.read_inbox(scope or self.scope, event_type=kind, **kw)["events"]

    def test_send_and_filter_structured_callback_restart(self):
        result = self.send(parse_mode="HTML", text="<b>Choose</b>")
        self.assertEqual("accepted", result["status"])
        self.assertEqual(result, self.send(parse_mode="HTML", text="<b>Choose</b>"))
        self.assertEqual(1, len(self.api.messages))
        keyboard = self.api.messages[0]["reply_markup"]["inline_keyboard"]
        self.assertEqual("HTML", self.api.messages[0]["parse_mode"])
        self.assertTrue(all(1 <= len(row[0]["callback_data"].encode()) <= 64 for row in keyboard))
        self.assertNotIn("proposal:42", str(keyboard))
        self.assertNotIn(self.scope_id, str(keyboard))
        self.send("feedback", event_type="shopping.feedback", context="deal:7", policy="per_sender")
        text = {"update_id": 1, "message": {"message_id": 90, "date": int(time.time()),
                "chat": {"id": 123, "type": "private"}, "from": {"id": 123, "is_bot": False},
                "text": "free text"}}
        self.poll(text, self.callback(2), self.callback(3, message_id=2, choice=1))
        self.assertTrue(self.api.assert_callbacks_enabled)
        self.assertEqual("Response recorded", self.api.answers[-1]["text"])
        self.assertEqual(["free text"], [e["text"] for e in self.store.read_inbox(self.scope, event_type="text")["events"]])
        approval = self.read()[0]
        self.assertEqual(("approval", "proposal:42", "yes", "q2", result["delivery_id"], 1),
                         tuple(approval[k] for k in ("event_type", "context", "choice_id",
                                                     "callback_id", "request_id", "message_id")))
        self.assertEqual(result["binding_id"], approval["binding_id"])
        self.assertNotIn("text", approval)
        self.assertNotIn(self.scope_id, str(approval))
        self.assertEqual([], self.read(context="proposal:other"))
        self.assertEqual("no", self.read(kind="shopping.feedback", context="deal:7")[0]["choice_id"])
        self.assertFalse(self.store.read_inbox(self.scope, 1, "approval")["more"])
        restored = Store(self.path, self.key)
        self.assertEqual([approval], restored.read_inbox(self.scope, event_type="approval")["events"])
        self.assertEqual([approval["id"]], restored.ack_inbox(self.scope, [approval["id"]])["settled"])
        self.assertEqual([], restored.read_inbox(self.scope, event_type="approval")["events"])

    def test_once_and_per_sender_after_ack_and_restart(self):
        self.send()
        self.poll(self.callback(1), self.callback(2, sender=124), self.callback(3, choice=1))
        event = self.read()[0]
        self.assertEqual([], self.read(self.other))
        self.store.ack_inbox(self.scope, [event["id"]])
        self.store = Store(self.path, self.key)
        self.service = TelegramDelivery(self.store, self.api)
        self.receiver = ChatDiscovery(self.service)
        self.poll(self.callback(1), self.callback(4), self.callback(5, sender=124))
        self.assertEqual([], self.read())
        self.assertEqual([], self.read(self.other))
        self.send("multiple", policy="per_sender")
        self.poll(self.callback(6, 2), self.callback(7, 2, sender=124, choice=1),
                  self.callback(8, 2, choice=1))
        self.assertEqual("yes", self.read()[0]["choice_id"])
        self.assertEqual([], self.read(self.other))
        self.assertEqual(1, len(self.read()))

    def test_wrong_identity_and_binding_revoke_regrant(self):
        self.send()
        cb = self.callback(1)
        wrong_message = dict(cb["callback_query"]["message"], message_id=999)
        wrong_chat = dict(cb["callback_query"]["message"], chat={"id": -999, "type": "supergroup"})
        token = cb["callback_query"]["data"]
        wrong_token = token[:-1] + ("A" if token[-1] != "A" else "B")
        self.poll(self.callback(1, sender=999), self.callback(2, message=wrong_message),
                  self.callback(3, message=wrong_chat), self.callback(4, data=wrong_token),
                  self.callback(5, data="arbitrary"), self.callback(6, **{"from": {"id": 123, "is_bot": True}}))
        self.assertEqual([], self.read())
        binding = self.store.get_destination(self.scope)["binding_id"]
        self.store.set_inbound(self.scope, binding, False, True)
        self.store.set_inbound(self.scope, binding, True)
        self.poll(self.callback(7))
        self.assertEqual([], self.read())
        self.send("before-rebind")
        old = self.store.get_destination(self.scope)
        self.store.record_discovery_update("101", 8, {"chat_id": "125", "chat_type": "private",
                                     "title": "New", "source": "command", "present": True})
        moved = self.store.rebind_destination(self.scope, old["binding_id"], "101", "125", "private", "New")
        self.store.set_inbound(self.scope, moved["binding_id"], True)
        self.poll(self.callback(9, message_id=2))
        self.assertEqual([], self.read())
        self.assertEqual([], self.read(self.other))
        self.assertEqual([], self.api.edits)

    def test_expiry_cleanup_keeps_pending_and_rejects_late_click(self):
        self.send(policy="per_sender", expires_in_seconds=60)
        self.send("unanswered", expires_in_seconds=60)
        self.poll(self.callback(1))
        event = self.read()[0]
        with self.store.connect() as db:
            db.execute("UPDATE interactive_requests SET expires_at=0")
        self.poll(self.callback(2, message_id=2))
        self.assertEqual([], self.read(self.other))
        self.assertEqual([event], self.read())
        self.assertEqual(1, len(self.api.edits))
        with self.store.connect() as db:
            self.assertEqual(0, db.execute("SELECT COUNT(*) FROM interactive_requests").fetchone()[0])
            self.assertEqual(0, db.execute("SELECT COUNT(*) FROM interactive_responses").fetchone()[0])
        self.assertEqual([event["id"]], self.store.ack_inbox(self.scope, [event["id"]])["settled"])

    def test_failure_uncertainty_and_idempotency(self):
        for status, failure in (
                ("unknown", BotApiError("telegram_outcome_unknown", uncertain=True)),
                ("failed", BotApiError("telegram_http_400"))):
            self.api.send_failure = failure
            result = self.send(status)
            self.assertEqual(status, result["status"])
            self.assertEqual(result, self.send(status))
        self.assertEqual(2, len(self.api.messages))
        self.poll(self.callback(1), self.callback(2, 2))
        self.assertEqual([], self.read())
        with self.assertRaises(DeliveryError):
            self.send("unknown", context="different")
        self.api.send_failure = None
        with patch.object(self.store, "finish", side_effect=sqlite3.OperationalError("disk")):
            with self.assertRaises(sqlite3.OperationalError):
                self.send("crash")
        self.poll(self.callback(3, 3))
        self.assertEqual([], self.read())
        self.assertEqual("unknown", self.send("crash")["status"])
        self.assertEqual(3, len(self.api.messages))
        self.assertEqual([], self.api.edits)

    def test_atomic_callback_offset_and_ack_failure(self):
        self.send()
        self.store.record_discovery_update("101", 1, None)
        with self.store.connect() as db:
            db.execute("""CREATE TRIGGER fail_offset BEFORE UPDATE ON discovery_offsets
                       WHEN NEW.next_offset=3 BEGIN SELECT RAISE(ABORT,'test'); END""")
        callback = self.callback(2)
        self.poll(callback)
        self.assertEqual("error", self.receiver.states["101"]["state"])
        self.assertEqual(2, self.store.discovery_offset("101"))
        self.assertEqual([], self.read())
        self.assertEqual([], self.api.answers)
        self.assertEqual([], self.api.edits)
        with self.store.connect() as db:
            self.assertEqual(0, db.execute("SELECT COUNT(*) FROM interactive_responses").fetchone()[0])
            db.execute("DROP TRIGGER fail_offset")
        self.api.answer_failure = BotApiError("telegram_http_400")
        self.poll(callback)
        self.assertEqual(3, self.store.discovery_offset("101"))
        event = self.read()[0]
        self.assertEqual(1, len(self.api.edits))
        self.poll(callback)
        self.assertEqual([event], self.read())
        self.assertEqual(1, len(self.api.edits))

    def test_backpressure_and_concurrent_clicks(self):
        self.send()
        with patch("telegram_service.store.INBOX_CAPACITY", 0):
            self.poll(self.callback(1))
            self.assertEqual("inbox_full", self.receiver.states["101"]["state"])
            self.assertIsNone(self.store.discovery_offset("101"))
            self.assertEqual([], self.api.answers)
            self.assertEqual([], self.api.edits)
        one = parse_callback_update(self.callback(1))
        two = parse_callback_update(self.callback(2, choice=1))
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.store.record_callback_update, "101", i, event)
                       for i, event in ((1, one), (2, two))]
            outcomes = [f.result() for f in futures]
        self.assertEqual(1, sum(status == "accepted" for status, _ in outcomes))
        self.assertEqual(1, sum(receipt is not None for _, receipt in outcomes))
        self.assertEqual(1, len(self.read()) + len(self.read(self.other)))

    def test_validation_and_no_implicit_grant(self):
        for args in ({"destination": "group"}, {"destination": "missing"}, {"event_type": "text"}, {"context": ""},
                     {"choices": [{"id": "a", "label": "A"}]}, {"policy": "unlimited"},
                     {"expires_in_seconds": 0}, {"text": "a" * 4097}, {"idempotency_key": ""}):
            with self.assertRaises(DeliveryError, msg=str(args)):
                self.send(**args)
        route = self.store.get_destination(self.scope)
        self.store.set_inbound(self.scope, route["binding_id"], False, True)
        with self.assertRaises(DeliveryError):
            self.send()
        self.store.set_inbound(self.scope, route["binding_id"], True)
        self.assertEqual([], self.api.messages)
        self.assertEqual([], self.store.recent())
        with patch("telegram_service.store.INTERACTIVE_CAPACITY", 0):
            with self.assertRaises(DeliveryError):
                self.send()
        self.assertEqual([], self.store.recent())

    def test_migration_preserves_t1_event_and_offset(self):
        self.store.record_discovery_update("101", 1, None, {
            "chat_id": "123", "chat_type": "private", "sender_id": "123",
            "message_id": 1, "message_date": int(time.time()), "text": "original"})
        old = self.store.read_inbox(self.scope, event_type="text")["events"]
        # Reconstruct the exact T1 table, retaining its original data.
        with self.store.connect() as db:
            db.execute("ALTER TABLE inbox_events RENAME TO inbox_events_t2")
            db.execute("""CREATE TABLE inbox_events(
                id TEXT PRIMARY KEY, scope_id TEXT NOT NULL REFERENCES inbox_scopes(id) ON DELETE CASCADE,
                bot_id TEXT NOT NULL, chat_id TEXT NOT NULL, sender_id TEXT NOT NULL,
                chat_type TEXT NOT NULL, update_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
                message_date INTEGER NOT NULL, event_type TEXT NOT NULL, text TEXT NOT NULL,
                received_at TEXT NOT NULL, UNIQUE(bot_id,chat_id,message_id))""")
            fields = ("id,scope_id,bot_id,chat_id,sender_id,chat_type,update_id,"
                      "message_id,message_date,event_type,text,received_at")
            db.execute(f"INSERT INTO inbox_events({fields}) SELECT {fields} FROM inbox_events_t2")
            db.execute("DROP TABLE inbox_events_t2")
        self.store = Store(self.path, self.key)
        self.service = TelegramDelivery(self.store, self.api)
        self.receiver = ChatDiscovery(self.service)
        self.assertEqual(old, self.store.read_inbox(self.scope, event_type="text")["events"])
        self.assertEqual(2, self.store.discovery_offset("101"))
        self.send(policy="per_sender")
        self.poll(self.callback(2), self.callback(3, sender=124))
        self.assertEqual(old, self.store.read_inbox(self.scope, event_type="text")["events"])
        self.assertEqual(1, len(self.read()))
        self.assertEqual(0, len(self.read(self.other)))
        self.assertEqual(old, Store(self.path, self.key).read_inbox(self.scope, event_type="text")["events"])

    def test_mcp_filter_and_send_contract(self):
        with patch.object(app, "_service", self.service), patch.object(app, "_discovery", self.receiver):
            result = asyncio.run(app.telegram_send_interactive(self.scope, "Choose", "approval",
                "proposal:42", [{"id": "y", "label": "Yes"}, {"id": "n", "label": "No"}],
                "mcp"))
            self.assertEqual("accepted", result["status"])
            self.assertNotIn("bot_id", result)
            self.poll(self.callback(1))
            self.assertEqual([], asyncio.run(app.telegram_inbox_read(self.scope, event_type="text"))["events"])
            result = asyncio.run(app.telegram_inbox_read(self.scope, event_type="approval"))
            self.assertEqual("y", result["events"][0]["choice_id"])
            self.assertEqual([result["events"][0]["id"]],
                             asyncio.run(app.telegram_inbox_ack([result["events"][0]["id"]], destination=self.scope))["settled"])

    def test_t2_grant_and_callback_migration(self):
        # Reconstruct pre-T3 grant schema; existing T2 request retains its
        # original responder generation and accepted pending events.
        self.send("old")
        self.send("unanswered")
        self.poll(self.callback(1))
        event = self.read()[0]
        with self.store.connect() as db:
            db.execute("DROP INDEX inbox_destination_binding")
            db.execute("ALTER TABLE inbox_scopes DROP COLUMN binding_id")
        self.store = Store(self.path, self.key)
        self.service = TelegramDelivery(self.store, self.api)
        self.receiver = ChatDiscovery(self.service)
        self.assertTrue(self.store.get_destination(self.scope)["inbound_enabled"])
        self.assertEqual(self.scope_id, next(s["id"] for s in self.store.inbox_admin()["scopes"] if s["chat_id"] == "123"))
        self.assertEqual([event], self.read())
        self.poll(self.callback(2, message_id=2))
        self.assertEqual(2, len(self.read()))
        self.assertEqual("accepted", self.send("old")["status"])
        self.assertEqual(2, len(self.api.messages))

    def test_unmatched_and_retired_legacy_grants_are_not_attached(self):
        old = self.store.get_destination(self.scope)
        self.store.delete_destination(self.scope, old["binding_id"])
        self.store.add_destination(self.scope, "101", "123", "First", "private")
        with self.store.connect() as db:
            db.execute("DROP INDEX inbox_destination_binding")
            db.execute("ALTER TABLE inbox_scopes DROP COLUMN binding_id")
            db.execute("INSERT INTO inbox_scopes(id,bot_id,chat_id,sender_id,granted_at) VALUES(?,?,?,?,?)",
                       ("a"*32, "101", "123", "123", 1))
            db.execute("INSERT INTO inbox_scopes(id,bot_id,chat_id,sender_id,granted_at) VALUES(?,?,?,?,?)",
                       ("b"*32, "101", "-100", "123", 1))
        self.store = Store(self.path, self.key)
        self.assertFalse(self.store.get_destination(self.scope)["inbound_enabled"])
        self.assertFalse(self.store.get_destination("group")["inbound_enabled"])
        self.assertTrue(self.store.get_destination(self.other)["inbound_enabled"])
        self.assertEqual(2, sum(s["binding_id"] is None for s in self.store.inbox_admin()["scopes"]))
        with self.assertRaises(DeliveryError):
            self.read()
        with self.assertRaises(DeliveryError):
            self.store.set_inbound(self.scope, self.store.get_destination(self.scope)["binding_id"], True)
        self.store.revoke_inbox("a"*32)
        self.store.set_inbound(self.scope, self.store.get_destination(self.scope)["binding_id"], True)
        self.assertEqual([], self.read())

    def test_button_styles_rows_and_idempotency(self):
        original = self.send("legacy")
        self.assertEqual(original, self.send("legacy", row_layout=[1, 1]))
        keyboard = self.api.messages[0]["reply_markup"]["inline_keyboard"]
        self.assertEqual([1, 1], [len(r) for r in keyboard])
        self.assertTrue(all("style" not in b for r in keyboard for b in r))
        choices = [{"id": "yes", "label": "Approve", "style": "success"},
                   {"id": "no", "label": "Reject", "style": "danger"},
                   {"id": "more", "label": "More", "style": "primary"},
                   {"id": "skip", "label": "Skip"}]
        result = self.send("styled", choices=choices, row_layout=[2, 1, 1])
        self.assertEqual(result, self.send("styled", choices=choices, row_layout=[2, 1, 1]))
        keyboard = self.api.messages[1]["reply_markup"]["inline_keyboard"]
        self.assertEqual([2, 1, 1], [len(r) for r in keyboard])
        self.assertEqual(["success", "danger", "primary", None],
                         [b.get("style") for r in keyboard for b in r])
        self.assertTrue(all(len(b["callback_data"].encode()) <= 64 for r in keyboard for b in r))
        with self.assertRaises(DeliveryError):
            self.send("styled", choices=choices, row_layout=[1, 3])
        with self.assertRaises(DeliveryError):
            self.send("styled", choices=[{**choices[0], "style": "primary"}, *choices[1:]],
                      row_layout=[2, 1, 1])
        self.assertEqual(2, len(self.api.messages))

    def test_invalid_style_and_layout_rejected_before_send(self):
        for style in ("red", "", None, 1, ["success"]):
            with self.assertRaises(DeliveryError):
                self.send(choices=[{"id": "yes", "label": "Yes", "style": style},
                                   {"id": "no", "label": "No"}])
        for layout in ([], [0, 2], [True, 1], [1], [3], [1, 1, 1], "2"):
            with self.assertRaises(DeliveryError):
                self.send(row_layout=layout)
        self.assertEqual([], self.api.messages)
        self.assertEqual([], self.store.recent())

    def test_completion_preserves_rendered_html_and_commits_before_edit(self):
        label = '<Yes> & "quoted" 😀'
        self.send(text="<b>😀 Choose</b> &amp; <i>review</i>", parse_mode="HTML",
                  choices=[{"id": "yes", "label": label}, {"id": "no", "label": "No"}])
        cb = self.callback(1)
        original = "😀 Choose & review"
        entities = [{"type": "bold", "offset": 0, "length": 9},
                    {"type": "italic", "offset": 12, "length": 6}]
        cb["callback_query"]["message"].update(text=original, entities=entities)
        checks = []
        def observe(method, payload):
            # A separate SQLite connection can already read the accepted event,
            # ledger and offset, and Telegram callback ACK has been attempted.
            restored = Store(self.path, self.key)
            event = restored.read_inbox(self.scope, event_type="approval")["events"][0]
            with restored.connect() as db:
                ledger = db.execute("SELECT COUNT(*) FROM interactive_responses").fetchone()[0]
            checks.append((event, restored.discovery_offset("101"), ledger, len(self.api.answers)))
        self.api.edit_hook = observe
        self.poll(cb)
        event = self.read()[0]
        self.assertEqual([(event, 2, 1, 1)], checks)
        stamp = event["received_at"][:19].replace("T", " ") + " UTC"
        self.assertEqual([("editMessageText", {"chat_id": "123", "message_id": 1,
            "reply_markup": {"inline_keyboard": []}, "text": original + "\n\nResponse: " + label + "\n" + stamp,
            "entities": entities})], self.api.edits)
        self.store.ack_inbox(self.scope, [event["id"]])
        self.poll(cb, self.callback(2, choice=1))
        self.assertEqual(1, len(self.api.edits))
        self.assertEqual([], self.read())

    def test_full_message_and_missing_text_remove_keyboard_without_truncation(self):
        self.send(text="😀" * 2048)
        self.send("missing")
        cb = self.callback(2, message_id=2)
        cb["callback_query"]["message"].pop("text")
        self.poll(self.callback(1), cb)
        self.assertEqual([("editMessageReplyMarkup", {"chat_id": "123", "message_id": n,
                          "reply_markup": {"inline_keyboard": []}}) for n in (1, 2)], self.api.edits)
        self.assertEqual(2, len(self.read()))
        self.assertEqual("polling", self.receiver.states["101"]["state"])

    def test_edit_failure_isolated_from_ack_and_duplicate_protection(self):
        self.send()
        self.api.edit_failures = {
            "editMessageText": BotApiError("telegram_outcome_unknown", uncertain=True),
            "editMessageReplyMarkup": RuntimeError("private diagnostic")}
        self.send("second")
        with self.assertLogs("telegram_service.service", level="WARNING") as logs:
            self.poll(self.callback(1), self.callback(2, message_id=2))
        self.assertNotIn("private diagnostic", str(logs.output))
        self.assertEqual(["editMessageText", "editMessageReplyMarkup"] * 2,
                         [method for method, _ in self.api.edits])
        self.assertEqual(2, len(self.api.answers))
        self.assertEqual("polling", self.receiver.states["101"]["state"])
        self.assertEqual(3, self.store.discovery_offset("101"))
        events = self.read()
        self.assertEqual(2, len(events))
        self.store.ack_inbox(self.scope, [e["id"] for e in events])
        self.poll(self.callback(3), self.callback(4, message_id=2))
        self.assertEqual([], self.read())
        self.assertEqual(4, len(self.api.edits))

    def test_plain_text_completion_and_mcp_layout(self):
        with patch.object(app, "_service", self.service):
            result = asyncio.run(app.telegram_send_interactive(
                self.scope, "Literal <b> & text", "approval", "proposal:42",
                [{"id": "yes", "label": "Yes", "style": "success"},
                 {"id": "no", "label": "No", "style": "danger"}],
                "mcp-styled", row_layout=[2]))
        self.assertEqual("accepted", result["status"])
        self.assertEqual(2, len(self.api.messages[0]["reply_markup"]["inline_keyboard"][0]))
        self.poll(self.callback(1, choice=1))
        method, payload = self.api.edits[0]
        self.assertEqual("editMessageText", method)
        self.assertTrue(payload["text"].startswith("Literal <b> & text\n\nResponse: No\n"))
        self.assertEqual([], payload["entities"])
        self.assertNotIn("parse_mode", payload)

    def test_optional_filters_global_order_and_more(self):
        self.store.add_bot("202", "second_bot", "Second", "fake-token-2")
        third = self.store.add_destination("third", "202", "125", "Third", "private")
        self.store.set_inbound("third", third["binding_id"], True)
        self.send("approval-first")
        self.send("feedback-other", destination=self.other, event_type="shopping.feedback")
        self.send("approval-other", destination=self.other, context="proposal:other")
        self.store.record_discovery_update("202", 100, None, {
            "chat_id": "125", "chat_type": "private", "sender_id": "125",
            "message_id": 1, "message_date": int(time.time()), "text": "oldest"})
        bot = next(b for b in self.store.list_bots() if b["id"] == "101")
        self.api.updates = [self.callback(1), self.callback(2, message_id=2, sender=124)]
        self.receiver.poll_bot(bot)
        self.store.record_discovery_update("202", 101, None, {
            "chat_id": "125", "chat_type": "private", "sender_id": "125",
            "message_id": 2, "message_date": int(time.time()), "text": "fourth"})
        self.api.updates = [self.callback(3, message_id=3, sender=124)]
        self.receiver.poll_bot(bot)
        all_events = self.store.read_inbox(limit=10)
        events = all_events["events"]
        self.assertEqual(["third", "first", "other", "third", "other"],
                         [e["destination"] for e in events])
        self.assertEqual(["text", "approval", "shopping.feedback", "text", "approval"],
                         [e["event_type"] for e in events])
        self.assertFalse(all_events["more"])
        self.assertEqual(["101", "202"], all_events["bot_ids"])
        first = self.store.read_inbox(limit=2)
        self.assertEqual(events[:2], first["events"])
        self.assertTrue(first["more"])
        self.assertEqual([events[2], events[4]], self.store.read_inbox(destination="other")["events"])
        self.assertEqual([events[0], events[3]], self.store.read_inbox(event_type="text")["events"])
        self.assertEqual([events[1], events[2]], self.store.read_inbox(context="proposal:42")["events"])
        both = self.store.read_inbox(event_type="approval", context="proposal:42", limit=1)
        self.assertEqual([events[1]], both["events"])
        self.assertFalse(both["more"])
        self.assertTrue(self.store.read_inbox(event_type="approval", limit=1)["more"])
        self.assertEqual([events[2]], self.store.read_inbox(destination="other",
            event_type="shopping.feedback", context="proposal:42")["events"])
        self.assertEqual([], self.store.read_inbox(destination="first", context="proposal:other")["events"])
        self.assertEqual(events, Store(self.path, self.key).read_inbox(limit=10)["events"])
        ids = [e["id"] for e in events]
        result = self.store.ack_inbox(event_ids=ids)
        self.assertEqual({"settled": ids, "not_pending": []}, result)
        self.assertEqual({"settled": [], "not_pending": ids}, self.store.ack_inbox(event_ids=ids))
        self.api.updates = [self.callback(4), self.callback(5, message_id=2, sender=124)]
        self.receiver.poll_bot(bot)
        self.assertEqual([], self.store.read_inbox()["events"])

    def test_unscoped_mcp_ack_and_receiver_status(self):
        from datetime import datetime, timezone, timedelta
        import os
        self.store.add_bot("202", "second_bot", "Second", "fake-token-2")
        third = self.store.add_destination("third", "202", "125", "Third", "private")
        self.store.set_inbound("third", third["binding_id"], True)
        self.send()
        # Poll only the first bot: the second is initially unobserved.
        self.api.updates = [self.callback(1)]
        self.receiver.poll_bot(next(b for b in self.store.list_bots() if b["id"] == "101"))
        with patch.object(app, "_service", self.service), patch.object(app, "_discovery", self.receiver), patch.dict(
                os.environ, {"TELEGRAM_DISCOVERY_ENABLED": "1", "TELEGRAM_DISCOVERY_GATE_FILE": ""}):
            result = asyncio.run(app.telegram_inbox_read())
            self.assertEqual("receiver_unavailable", result["status"])
            self.assertEqual("not_started", result["receiver"]["bots"]["202"]["state"])
            self.assertEqual("approval", result["events"][0]["event_type"])
            self.assertEqual("ok", asyncio.run(app.telegram_inbox_read("first"))["status"])
            self.receiver.states["202"] = {"state": "polling",
                "checked_at": (datetime.now(timezone.utc)-timedelta(minutes=4)).isoformat()}
            self.assertEqual("stale", asyncio.run(app.telegram_inbox_read())["receiver"]["bots"]["202"]["state"])
            self.receiver.states["202"]["checked_at"] = datetime.now(timezone.utc).isoformat()
            self.assertEqual("ok", asyncio.run(app.telegram_inbox_read())["status"])
            event_id = result["events"][0]["id"]
            self.assertEqual([event_id], asyncio.run(app.telegram_inbox_ack(event_ids=[event_id]))["settled"])
            self.assertEqual([], asyncio.run(app.telegram_inbox_read())["events"])
            with patch.dict(os.environ, {"TELEGRAM_DISCOVERY_ENABLED": "0"}):
                result = asyncio.run(app.telegram_inbox_read())
                self.assertEqual("disabled", result["receiver"]["state"])
                self.assertEqual("receiver_unavailable", result["status"])

    def test_callback_timing_diagnostics_are_sanitized_and_ack_precedes_edit(self):
        self.send(text="private-message-content", context="private-context")
        self.api.answer_failure = BotApiError("telegram_http_400", description="private-error-description")
        cb = self.callback(1)
        private_token = cb["callback_query"]["data"]
        with self.assertLogs("uvicorn.error.telegram.receiver", level="INFO") as logs:
            self.poll(cb)
        message = "\n".join(logs.output)
        self.assertIn("lock_wait_ms=", message)
        self.assertIn("durable_ms=", message)
        self.assertIn("outcome=accepted", message)
        self.assertIn("total_ms=", message)
        self.assertIn("ack=failed", message)
        self.assertIn("ack_ms=", message)
        self.assertIn("edit_attempted=True", message)
        self.assertIn("edit_ms=", message)
        for secret in ("fake-token", private_token, "private-message-content",
                       "private-context", "private-error-description"):
            self.assertNotIn(secret, message)
        self.assertEqual(1, len(self.read()))
        self.assertEqual(1, len(self.api.answers))
        self.assertEqual(1, len(self.api.edits))
        with self.assertLogs("uvicorn.error.telegram.receiver", level="INFO") as logs:
            self.poll(self.callback(2))
        self.assertIn("outcome=duplicate", "\n".join(logs.output))
        self.assertIn("edit_attempted=False", "\n".join(logs.output))
        self.assertEqual(1, len(self.api.edits))
