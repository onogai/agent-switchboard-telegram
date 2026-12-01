"""Single Telegram update receiver for discovery and explicitly authorized text."""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from time import perf_counter
from typing import Callable

from .bot_api import BotApiError
from .service import TelegramDelivery

# Inherit the existing Uvicorn INFO handler in the deployed container.
timing_log = logging.getLogger("uvicorn.error.telegram.receiver")

_TYPES = {"private", "group", "supergroup", "channel"}
_MEMBER = {"member", "administrator", "creator"}
_REGISTER = re.compile(r"^/register(?:@([a-zA-Z0-9_]+))?(?:\s|$)", re.IGNORECASE)


def parse_chat_update(update: dict, bot_id: str, bot_username: str) -> dict | None:
    """Return only minimal chat metadata. Unrelated messages are not persisted."""
    source = None
    present = True
    chat = None
    membership = update.get("my_chat_member")
    if isinstance(membership, dict):
        member = membership.get("new_chat_member", {})
        user = member.get("user", {}) if isinstance(member, dict) else {}
        if str(user.get("id", "")) != bot_id:
            return None
        chat = membership.get("chat")
        state = member.get("status")
        present = state in _MEMBER or (
            state == "restricted" and member.get("is_member") is True)
        source = "membership"
    else:
        message = update.get("message") or update.get("channel_post")
        if not isinstance(message, dict):
            return None
        chat = message.get("chat")
        raw_text = message.get("text")
        match = _REGISTER.match(raw_text) if isinstance(raw_text, str) else None
        if not match:
            return None
        name = match.group(1)
        if name and name.lower() != bot_username.lower():
            return None
        if not name and (not isinstance(chat, dict) or chat.get("type") != "private"):
            return None  # groups/channels must address the command to this bot
        source = "command"

    if not isinstance(chat, dict):
        return None
    chat_id = chat.get("id")
    chat_type = chat.get("type")
    if type(chat_id) is not int or chat_type not in _TYPES:
        return None
    title = chat.get("title") or chat.get("first_name") or str(chat_id)
    if not isinstance(title, str):
        title = str(chat_id)
    return {
        "chat_id": str(chat_id), "chat_type": chat_type,
        "title": title.strip()[:120] or str(chat_id),
        "source": source, "present": present,
    }


def parse_inbound_update(update: dict) -> dict | None:
    """Extract ordinary human text; authorization is checked in the DB transaction."""
    message = update.get("message")
    if not isinstance(message, dict) or message.get("sender_chat") or message.get("via_bot"):
        return None
    sender = message.get("from")
    chat = message.get("chat")
    text = message.get("text")
    if (not isinstance(sender, dict) or sender.get("is_bot") is not False
            or type(sender.get("id")) is not int or sender["id"] <= 0
            or not isinstance(chat, dict) or type(chat.get("id")) is not int
            or chat.get("type") not in ("private", "group", "supergroup")
            or type(message.get("message_id")) is not int or message["message_id"] <= 0
            or type(message.get("date")) is not int or message["date"] <= 0
            or not isinstance(text, str) or not text.strip() or len(text) > 4096
            or text.lstrip().startswith("/")):
        return None
    try:
        if len(text.encode("utf-16-le")) > 8192:
            return None
    except UnicodeError:
        return None
    return {"chat_id": str(chat["id"]), "chat_type": chat["type"],
            "sender_id": str(sender["id"]), "message_id": message["message_id"],
            "message_date": message["date"], "text": text}


_CALLBACK_DATA = re.compile(r"^i:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}):([A-Za-z0-9_-]{22})$")


def parse_callback_update(update: dict) -> dict | None:
    """Extract a callback ID for Telegram ACK, plus validated transport fields."""
    query = update.get("callback_query")
    if not isinstance(query, dict):
        return None
    callback_id = query.get("id")
    if not isinstance(callback_id, str) or not 1 <= len(callback_id) <= 128:
        return None
    event = {"callback_id": callback_id}
    sender = query.get("from")
    message = query.get("message")
    data = query.get("data")
    match = _CALLBACK_DATA.fullmatch(data) if isinstance(data, str) else None
    if (not match or not isinstance(sender, dict) or sender.get("is_bot") is not False
            or type(sender.get("id")) is not int or sender["id"] <= 0
            or not isinstance(message, dict) or type(message.get("message_id")) is not int
            or message["message_id"] <= 0 or type(message.get("date")) is not int
            or message["date"] <= 0):
        return event
    chat = message.get("chat")
    if (not isinstance(chat, dict) or type(chat.get("id")) is not int
            or chat.get("type") not in ("private", "group", "supergroup")):
        return event
    return {**event, "request_id": match.group(1), "choice_token": match.group(2),
            "sender_id": str(sender["id"]), "chat_id": str(chat["id"]),
            "chat_type": chat["type"], "message_id": message["message_id"],
            "message_date": message["date"]}


class ChatDiscovery:
    """One receiver inside the Telegram container; no public HTTP routes or agents."""
    def __init__(self, service: TelegramDelivery):
        self.service = service
        self.states: dict[str, dict] = {}
        self._webhook_checked: set[str] = set()

    def poll_bot(self, bot: dict) -> int:
        bot_id = bot["id"]
        try:
            token = self.service.store.bot_token(bot_id)
            if bot_id not in self._webhook_checked:
                info = self.service.api.call(token, "getWebhookInfo")
                if not isinstance(info, dict):
                    raise BotApiError("telegram_invalid_webhook_info")
                if info.get("url"):
                    self.states[bot_id] = {"state": "webhook_conflict",
                                           "detail": "Telegram webhook already configured"}
                    return 0
                self._webhook_checked.add(bot_id)
            payload = {"timeout": 30, "limit": 100,
                       "allowed_updates": ["my_chat_member", "message", "channel_post", "callback_query"]}
            offset = self.service.store.discovery_offset(bot_id)
            if offset is not None:
                payload["offset"] = offset
            updates = self.service.api.call(token, "getUpdates", payload)
            if not isinstance(updates, list):
                raise BotApiError("telegram_invalid_updates")
            if any(not isinstance(u, dict) or type(u.get("update_id")) is not int
                   or u["update_id"] < 0 for u in updates):
                raise BotApiError("telegram_invalid_updates")
            count = 0
            for update in sorted(updates, key=lambda u: u["update_id"]):
                callback = parse_callback_update(update)
                if callback is not None:
                    outcome = self._process_callback(token, bot_id, update, callback)
                    if outcome == "full":
                        self.states[bot_id] = {"state": "inbox_full", "detail": "inbox_capacity"}
                        return count
                    continue
                event = parse_chat_update(update, bot_id, bot["username"])
                if not self.service.store.record_discovery_update(
                        bot_id, update["update_id"], event, parse_inbound_update(update)):
                    self.states[bot_id] = {"state": "inbox_full", "detail": "inbox_capacity"}
                    return count
                count += int(event is not None)
            self.states[bot_id] = {"state": "polling",
                                   "checked_at": datetime.now(timezone.utc).isoformat()}
            return count
        except BotApiError as exc:
            # getUpdates rejects a conflicting webhook or another receiver.
            # Recheck on the next bounded retry, not on the healthy path.
            if exc.code == "telegram_http_409":
                self._webhook_checked.discard(bot_id)
            self.states[bot_id] = {"state": "receiver_conflict" if exc.code == "telegram_http_409" else "error",
                                   "detail": exc.code}
            return 0
        except Exception:
            self.states[bot_id] = {"state": "error", "detail": "receiver_unavailable"}
            return 0

    def _process_callback(self, token: str, bot_id: str, update: dict, callback: dict) -> str:
        started = perf_counter()
        outcome, ack_status = "error", "skipped"
        ack_ms = edit_ms = 0.0
        edit_attempted = False
        try:
            outcome, receipt = self.service.record_callback_update(bot_id, update["update_id"], callback)
            if outcome == "full":
                return outcome
            # The spinner ACK and edit remain strictly after durable settlement.
            ack_started = perf_counter()
            try:
                self.service.api.call(token, "answerCallbackQuery", {
                    "callback_query_id": callback["callback_id"],
                    "text": ("Response recorded" if outcome == "accepted"
                             else "Response unavailable or already recorded"),
                })
                ack_status = "ok"
            except BotApiError:
                ack_status = "failed"
            finally:
                ack_ms = (perf_counter() - ack_started) * 1000
            if receipt is not None:
                edit_started = perf_counter()
                edit_attempted = True
                try:
                    self.service.complete_interactive_message(
                        token, receipt, update["callback_query"]["message"])
                finally:
                    edit_ms = (perf_counter() - edit_started) * 1000
            return outcome
        finally:
            timing_log.info(
                "Telegram callback outcome=%s total_ms=%.1f ack=%s ack_ms=%.1f edit_attempted=%s edit_ms=%.1f",
                outcome, (perf_counter() - started) * 1000, ack_status, ack_ms, edit_attempted, edit_ms)

    def poll_once(self, gate_open: Callable[[], bool] | None = None) -> bool:
        """Run the existing sequential polling round; True allows immediate repoll."""
        if gate_open is not None and not gate_open():
            self._webhook_checked.clear()
            return False
        self.service.store.cleanup_interactive()
        bots = [bot for bot in self.service.store.list_bots() if bot["enabled"]]
        self._webhook_checked.intersection_update(bot["id"] for bot in bots)
        # No enabled bots or any unsuccessful poll requires bounded backoff.
        healthy = bool(bots)
        for bot in bots:
            # A gate may close while an earlier bot is long polling.
            if gate_open is not None and not gate_open():
                self._webhook_checked.clear()
                return False
            self.poll_bot(bot)
            if self.states[bot["id"]]["state"] != "polling":
                healthy = False
        return healthy
