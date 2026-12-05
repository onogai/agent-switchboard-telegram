"""Empty webhook notifications for pending inbox items, not event delivery."""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import time

import httpx

from .store import Store, now

# Trigger tokens may be in URL paths or queries. HTTPX logs full URLs at INFO.
logging.getLogger("httpx").setLevel(logging.WARNING)


class InboxNotifier:
    def __init__(self, store: Store):
        self.store = store
        self.last_attempt = {}
        self.last_result = {}

    async def _notify(self, webhook):
        webhook_id = webhook["webhook_id"]
        # A failed attempt uses the same interval as a successful attempt.
        # No URL, response body or transport exception is logged or returned.
        self.last_attempt[webhook_id] = time.monotonic()
        result = {"attempted_at": now()}
        try:
            async with asyncio.timeout(10):
                # A fresh client keeps cookies and connections local to this attempt.
                async with httpx.AsyncClient(follow_redirects=False, trust_env=False,
                                             timeout=5.0) as client:
                    async with client.stream("POST", webhook["webhook_url"], content=b"") as response:
                        result["http_status"] = response.status_code
                        result["status"] = "ok" if 200 <= response.status_code < 300 else "http_error"
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError):
            result["status"] = "request_failed"
        self.last_result[webhook_id] = result

    async def poll_once(self, gate_open=lambda: True):
        if not gate_open():
            self.last_attempt.clear()
            return
        webhooks = await asyncio.to_thread(self.store.list_inbox_webhooks)
        if not gate_open():
            self.last_attempt.clear()
            return
        existing = {w["webhook_id"] for w in webhooks}
        for webhook_id in set(self.last_result) - existing:
            self.last_result.pop(webhook_id, None)
        for webhook_id in set(self.last_attempt) - existing:
            self.last_attempt.pop(webhook_id, None)
        due = []
        current = time.monotonic()
        for webhook in webhooks:
            webhook_id = webhook["webhook_id"]
            if not webhook["pending"]:
                self.last_attempt.pop(webhook_id, None)
            elif (webhook_id not in self.last_attempt or
                  current - self.last_attempt[webhook_id] >= webhook["repeat_interval_seconds"]):
                due.append(webhook)
        # One round at a time; each configured webhook has at most one
        # in-flight request. A slow endpoint cannot block Telegram receiving.
        await asyncio.gather(*(self._notify(w) for w in due))

    async def run(self, gate_open):
        while True:
            if gate_open():
                try:
                    await self.poll_once(gate_open)
                except sqlite3.Error:
                    pass  # retry local state on the next round
            else:
                self.last_attempt.clear()
            await asyncio.sleep(1)
