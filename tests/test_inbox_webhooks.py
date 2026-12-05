import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from cryptography.fernet import Fernet

from telegram_service.notifier import InboxNotifier
from telegram_service.store import Store, TelegramAddonError


class InboxWebhookTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "db.sqlite"
        self.key = Fernet.generate_key().decode()
        self.store = Store(self.path, self.key)
        self.store.add_bot("101", "bot", "Bot", "fake-token")
        for alias, chat_id in (("test", "123"), ("other", "124")):
            row = self.store.add_chat_alias(alias, "101", chat_id, alias, "private")
            self.store.set_inbox_enabled(alias, row["binding_id"], True)
        self.notifier = InboxNotifier(self.store)
        self.requests = []
        self.status = 204
        self.clock = 100
        self.client_class = httpx.AsyncClient
        self.transport_handler = self.handle
        self.clients = []
        client_patch = patch("telegram_service.notifier.httpx.AsyncClient", side_effect=self.make_client)
        client_patch.start()
        self.addCleanup(client_patch.stop)

    def make_client(self, **kwargs):
        client = self.client_class(transport=httpx.MockTransport(self.transport_handler), **kwargs)
        self.clients.append(client)
        return client

    def handle(self, request):
        self.requests.append(request)
        return httpx.Response(self.status, headers={"Location": "http://other/redirect"})

    def add(self, alias="test", item_type=None, url="http://addon-tasks:8776/hook/token", interval=60):
        return self.store.add_inbox_webhook(alias, url, item_type, interval)

    def message(self, number, chat="123"):
        self.store.record_update("101", number, None, {
            "chat_id": chat, "sender_id": chat, "chat_type": "private",
            "message_id": number, "message_date": int(time.time()), "text": "hello"})

    async def tick(self, advance=0):
        self.clock += advance
        with patch("telegram_service.notifier.time.monotonic", return_value=self.clock):
            await self.notifier.poll_once()

    async def test_empty_signal_filter_repeat_and_ack(self):
        self.add(item_type="text")
        self.add(item_type="approval", url="http://addon-tasks:8776/approval")
        await self.tick()
        self.assertEqual([], self.requests)
        self.message(1, "124")
        await self.tick()
        self.assertEqual([], self.requests)
        self.message(2)
        await self.tick()
        self.assertEqual(1, len(self.requests))
        self.assertEqual("POST", self.requests[0].method)
        self.assertEqual(b"", self.requests[0].content)
        self.assertEqual("/hook/token", self.requests[0].url.path)
        self.assertEqual(1, len(self.store.read_inbox("test")["items"]))
        await self.tick(59)
        self.assertEqual(1, len(self.requests))
        await self.tick(1)
        self.assertEqual(2, len(self.requests))
        self.store.ack_inbox("test", [self.store.read_inbox("test")["items"][0]["id"]])
        await self.tick(1)
        self.message(3)
        await self.tick(1)
        self.assertEqual(3, len(self.requests))

    async def test_failure_redirect_restart_and_removal(self):
        w = self.add()
        self.message(1)
        self.status = 302
        await self.tick()
        self.assertEqual(1, len(self.requests))
        self.assertEqual("http_error", self.notifier.last_result[w["webhook_id"]]["status"])
        await self.tick(60)
        self.assertEqual(2, len(self.requests))
        self.store = Store(self.path, self.key)
        self.notifier = InboxNotifier(self.store)
        await self.tick()
        self.assertEqual(3, len(self.requests))
        self.assertTrue(self.store.remove_inbox_webhook(w["webhook_id"])["removed"])
        self.assertFalse(self.store.remove_inbox_webhook(w["webhook_id"])["removed"])
        await self.tick(60)
        self.assertEqual(3, len(self.requests))
        self.assertEqual(1, len(self.store.read_inbox("test")["items"]))

    async def test_suspend_resume_and_inbox_lifetime(self):
        w = self.add()
        self.assertEqual(w["webhook_id"], self.add(interval=5)["webhook_id"])
        self.assertEqual(5, self.store.list_inbox_webhooks()[0]["repeat_interval_seconds"])
        self.message(1)
        self.store.set_chat_alias_enabled("test", False)
        await self.tick()
        self.assertEqual([], self.requests)
        self.assertFalse(self.store.list_inbox_webhooks()[0]["active"])
        self.store.set_chat_alias_enabled("test", True)
        await self.tick()
        self.assertEqual(1, len(self.requests))
        binding = self.store.get_chat_alias("test")["binding_id"]
        self.store.set_inbox_enabled("test", binding, False, confirm=True)
        self.store.set_inbox_enabled("test", binding, True)
        self.assertEqual([], self.store.list_inbox_webhooks())
        self.message(2)
        await self.tick(60)
        self.assertEqual(1, len(self.requests))

    async def test_network_failure_and_invalid_url_are_isolated(self):
        failed = self.add(url="http://bad/hook")
        invalid = self.add(url="http://invalid/hook")
        healthy = self.add(url="http://good/hook")
        self.message(1)

        def handle(request):
            if request.url.host == "bad":
                raise httpx.ConnectError("private URL", request=request)
            if request.url.host == "invalid":
                raise httpx.InvalidURL("private URL")
            return httpx.Response(204)

        self.transport_handler = handle
        await self.notifier.poll_once()
        self.assertEqual("request_failed", self.notifier.last_result[failed["webhook_id"]]["status"])
        self.assertEqual("request_failed", self.notifier.last_result[invalid["webhook_id"]]["status"])
        self.assertEqual("ok", self.notifier.last_result[healthy["webhook_id"]]["status"])
        self.assertNotIn("private URL", str(self.notifier.last_result))
        self.assertEqual(1, len(self.store.read_inbox("test")["items"]))

    async def test_gate_closes_during_local_read(self):
        self.add()
        self.message(1)
        gate = True
        read = self.store.list_inbox_webhooks

        def close_after_read():
            nonlocal gate
            rows = read()
            gate = False
            return rows

        with patch.object(self.store, "list_inbox_webhooks", side_effect=close_after_read):
            await self.notifier.poll_once(lambda: gate)
        self.assertEqual([], self.requests)
        gate = True
        await self.notifier.poll_once(lambda: gate)
        self.assertEqual(1, len(self.requests))

    async def test_redirect_never_followed(self):
        self.add()
        self.message(1)
        self.status = 302
        await self.notifier.poll_once()
        self.assertEqual(1, len(self.requests))

    async def test_attempts_do_not_share_cookies(self):
        self.add(url="http://same/hook/a")
        self.add(url="http://same/hook/b")
        self.message(1)

        def handle(request):
            self.requests.append(request)
            return httpx.Response(204, headers={"Set-Cookie": "session=private; Path=/"})

        self.transport_handler = handle
        await self.tick()
        await self.tick(60)
        self.assertEqual(4, len(self.requests))
        self.assertEqual(4, len(self.clients))
        self.assertTrue(all(client.is_closed for client in self.clients))
        self.assertTrue(all("cookie" not in request.headers for request in self.requests))

    async def test_real_invalid_url_does_not_stop_healthy_webhook(self):
        invalid = self.add(url="http://☃/hook")
        healthy = self.add(url="http://good/hook")
        self.message(1)
        await self.tick()
        self.assertEqual("request_failed", self.notifier.last_result[invalid["webhook_id"]]["status"])
        self.assertEqual("ok", self.notifier.last_result[healthy["webhook_id"]]["status"])

    async def test_validation(self):
        for url in ("file:///etc/passwd", "http://a:b@host/hook", "https://host/#x", "http://host:99999", "http://host/a b"):
            with self.subTest(url=url), self.assertRaises(TelegramAddonError):
                self.add(url=url)
        with self.assertRaises(TelegramAddonError):
            self.add(interval=0)
        with self.assertRaises(TelegramAddonError):
            self.add(item_type="BAD")
        with self.assertRaises(TelegramAddonError):
            self.add(alias="missing")
