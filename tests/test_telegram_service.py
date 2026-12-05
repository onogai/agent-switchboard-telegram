"""Independent Telegram service tests; no Bot API network traffic."""
import tempfile
import io
import json
import urllib.error
from unittest.mock import patch
import unittest
from pathlib import Path
from legacy_fixture import to_legacy_schema

from cryptography.fernet import Fernet

from telegram_service.bot_api import BotApi, BotApiError
from telegram_service.service import TelegramService, split_text
from telegram_service.store import TelegramAddonError, Store


class FakeBot:
    def __init__(self):
        self.calls = []
        self.fail_on = None

    def call(self, token, method, payload=None):
        self.calls.append((token, method, payload))
        if self.fail_on == method:
            raise BotApiError("telegram_outcome_unknown", uncertain=True)
        if method == "getMe":
            return {"id": 101, "username": "test_bot"}
        if method == "getChat":
            return {"id": -10012345, "type": "channel"}
        if method == "sendMessage":
            return {"message_id": 50 + sum(c[1] == "sendMessage" for c in self.calls)}
        raise AssertionError(method)


class TelegramServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "telegram.sqlite3"
        self.bot = FakeBot()
        self._key = Fernet.generate_key().decode()
        self.store = Store(self.path, self._key)
        self.service = TelegramService(self.store, self.bot)
        self.service.register_bot("secret_token", "Main bot")
        self.service.register_chat_alias("news", "101", "-10012345", "News")

    def test_list_tokens_private_and_database_encrypted(self):
        self.assertNotIn("secret_token", self.path.read_bytes().decode("utf-8", "ignore"))
        self.assertNotIn("secret_token", str(self.store.list_bots()))
        self.assertNotIn("secret_token", str(self.store.list_chat_aliases()))
        self.assertEqual(["news"], [d["alias"] for d in self.store.list_chat_aliases(True)])

    def test_active_allowlist_and_no_fallback(self):
        with self.assertRaisesRegex(TelegramAddonError, "Unknown chat alias"):
            self.service.send("-10099999", "nope")
        self.store.set_chat_alias_enabled("news", False)
        with self.assertRaisesRegex(TelegramAddonError, "disabled"):
            self.service.send("news", "nope")
        self.assertEqual(0, len([c for c in self.bot.calls if c[1] == "sendMessage"]))

    def test_idempotency_success_and_conflict(self):
        first = self.service.send("news", "Hello", "task:1:news")
        second = self.service.send("news", "Hello", "task:1:news")
        self.assertEqual("accepted", first["status"])
        self.assertEqual(first, second)
        self.assertEqual(1, len([c for c in self.bot.calls if c[1] == "sendMessage"]))
        with self.assertRaisesRegex(TelegramAddonError, "Idempotency"):
            self.service.send("news", "Different", "task:1:news")

    def test_timeout_unknown_is_not_retried(self):
        self.bot.fail_on = "sendMessage"
        first = self.service.send("news", "Hello", "task:2:news")
        self.assertEqual("unknown", first["status"])
        self.assertEqual(first, self.service.send("news", "Hello", "task:2:news"))
        self.assertEqual(1, len([c for c in self.bot.calls if c[1] == "sendMessage"]))

    def test_long_unicode_text_split_without_loss(self):
        text = "😀" * 2300
        parts = split_text(text)
        self.assertEqual(text, "".join(parts))
        self.assertEqual(2, len(parts))
        delivery = self.service.send("news", text)
        self.assertEqual("accepted", delivery["status"])
        self.assertEqual(2, delivery["parts_sent"])

    def test_idempotency_survives_process_restart(self):
        result = self.service.send("news", "Hello", "stable-key")
        other = TelegramService(self.store, self.bot)
        self.assertEqual(result, other.send("news", "Hello", "stable-key"))
        self.assertEqual(1, len([c for c in self.bot.calls if c[1] == "sendMessage"]))

    def test_mutated_bot_fails_closed(self):
        self.store.set_bot("101", False)
        self.assertFalse(self.store.list_chat_aliases(True))
        with self.assertRaisesRegex(TelegramAddonError, "disabled"):
            self.service.send("news", "message")

    def test_rejected_message_does_not_fallback(self):
        self.bot.fail_on = "sendMessage"
        result = self.service.send("news", "Rejected")
        self.assertEqual("unknown", result["status"])
        self.assertEqual(0, result["parts_sent"])

    def test_abandoned_attempt_is_not_resubmitted(self):
        record, first = self.store.begin_send("news", "send", {"text": "Hello"}, "crash-key")
        self.assertTrue(first)
        outcome = self.service.send("news", "Hello", "crash-key")
        self.assertEqual(record["send_id"], outcome["send_id"])
        self.assertEqual("unknown", outcome["status"])
        self.assertEqual(0, len([c for c in self.bot.calls if c[1] == "sendMessage"]))

    def test_bot_api_400_preserves_safe_description(self):
        token = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef123456"
        error = urllib.error.HTTPError(
            "https://api.telegram.org/bot" + token + "/pinChatMessage",
            400, "Bad Request", None, io.BytesIO(json.dumps({
                "ok": False, "error_code": 400,
                "description": "Bad Request: not enough rights " + token}).encode()))
        with patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaises(BotApiError) as ctx:
                BotApi().call(token, "pinChatMessage", {"chat_id": -10012345})
        self.assertEqual(400, ctx.exception.error_code)
        self.assertIn("not enough rights", ctx.exception.description)
        self.assertNotIn(token, ctx.exception.description)
        self.assertNotIn(token, str(ctx.exception))

    def test_existing_sqlite_migrates_diagnostic_columns(self):
        to_legacy_schema(self.store)
        with self.store.connect() as db:
            db.execute("DROP TABLE deliveries")
            db.execute("""CREATE TABLE deliveries (
                id TEXT PRIMARY KEY, destination TEXT NOT NULL, operation TEXT NOT NULL,
                idempotency_key TEXT UNIQUE, request_hash TEXT NOT NULL,
                status TEXT NOT NULL, message_ids TEXT NOT NULL DEFAULT '[]',
                parts_sent INTEGER NOT NULL DEFAULT 0,
                error_code TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
        restored = Store(self.path, self._key)
        with restored.connect() as db:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(sends)")}
        self.assertIn("error_description", columns)
        self.assertIn("telegram_error_code", columns)



    def test_bot_api_long_poll_http_timeout_only_for_get_updates(self):
        import io
        import json
        from telegram_service.bot_api import BotApi
        from unittest.mock import patch
        methods = ("getUpdates", "getWebhookInfo", "sendMessage", "answerCallbackQuery",
                   "editMessageText", "editMessageReplyMarkup")
        for method in methods:
            with patch("urllib.request.urlopen", return_value=io.BytesIO(
                    json.dumps({"ok": True, "result": []}).encode())) as opened:
                BotApi().call("fake-token", method, {"timeout": 30} if method == "getUpdates" else {})
                self.assertEqual(45 if method == "getUpdates" else 15, opened.call_args.kwargs["timeout"])

class TelegramMcpErrorTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_html_returns_specific_mcp_error_without_delivery(self):
        from fastmcp import Client
        from telegram_service import app

        with tempfile.TemporaryDirectory() as tmp:
            bot = FakeBot()
            service = TelegramService(
                Store(Path(tmp) / "telegram.sqlite3", Fernet.generate_key().decode()), bot)
            service.register_bot("secret_token", "Main bot")
            service.register_chat_alias("news", "101", "-10012345", "News")
            with patch.object(app, "_service", service):
                async with Client(app.mcp) as client:
                    result = await client.call_tool(
                        "telegram_send",
                        {"chat_alias": "news", "text": "Hello<br>World", "parse_mode": "HTML"},
                        raise_on_error=False)
                    self.assertTrue(result.is_error)
                    self.assertIn("Unsupported Telegram HTML tag: br", result.content[0].text)
                    self.assertFalse([c for c in bot.calls if c[1] == "sendMessage"])
                    self.assertNotIn("secret_token", result.content[0].text)

                    accepted = await client.call_tool(
                        "telegram_send",
                        {"chat_alias": "news", "text": "<b>Hello</b>", "parse_mode": "HTML"})
                    self.assertFalse(accepted.is_error)
                    self.assertEqual(1, len([c for c in bot.calls if c[1] == "sendMessage"]))


if __name__ == "__main__":
    unittest.main()
