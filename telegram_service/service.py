"""Telegram delivery facade. Owns all routing, bot API and persistent results."""
from __future__ import annotations

import logging
import re
import secrets
from threading import RLock
from time import perf_counter

from .bot_api import BotApi, BotApiError
from .store import DeliveryError, Store, EVENT_TYPE
from .formatting import format_parts, split_text, units, PART_UNITS

logger = logging.getLogger(__name__)
timing_log = logging.getLogger("uvicorn.error.telegram.receiver")

class TelegramDelivery:
    def __init__(self, store: Store, api: BotApi | None = None):
        self.store = store
        self.api = api or BotApi()
        # Serialize outbound attempts, rebind and callback validation within the Hub.
        self._delivery_lock = RLock()

    def register_bot(self, token: str, label: str) -> dict:
        if not isinstance(token, str) or not isinstance(label, str):
            raise DeliveryError("Invalid bot credentials")
        result = self.api.call(token, "getMe")
        return self.store.add_bot(str(result["id"]), result.get("username", ""), label, token)

    def register_destination(self, slug: str, bot_id: str, chat_id: str,
                             label: str) -> dict:
        token = self.store.bot_token(bot_id)
        result = self.api.call(token, "getChat", {"chat_id": chat_id})
        actual = str(result["id"])
        if actual != chat_id:
            raise DeliveryError("Telegram returned a different chat ID")
        with self._delivery_lock:
            return self.store.add_destination(slug, bot_id, actual, label, result["type"])

    def delete_destination(self, slug: str, expected_binding_id: str) -> dict:
        with self._delivery_lock:
            return self.store.delete_destination(slug, expected_binding_id)

    def rebind_destination(self, slug: str, expected_binding_id: str,
                           bot_id: str, chat_id: str, label: str) -> dict:
        token = self.store.bot_token(bot_id)
        result = self.api.call(token, "getChat", {"chat_id": chat_id})
        if str(result["id"]) != chat_id:
            raise DeliveryError("Telegram returned a different chat ID")
        with self._delivery_lock:
            return self.store.rebind_destination(
                slug, expected_binding_id, bot_id, chat_id, result["type"], label)

    def send(self, destination: str, text: str, idempotency_key: str | None = None,
             parse_mode: str | None = None) -> dict:
        with self._delivery_lock:
            return self._send_locked(destination, text, idempotency_key, parse_mode)

    def _send_locked(self, destination: str, text: str, idempotency_key: str | None = None,
                     parse_mode: str | None = None) -> dict:
        parts = format_parts(text, parse_mode)
        target, token = self.store.active_target(destination)
        record, first = self.store.begin(destination, "send",
                                         {"text": text, **({"parse_mode": parse_mode} if parse_mode else {})}, idempotency_key,
                                         target["binding_id"])
        if not first:
            return record
        ids = []
        try:
            for part in parts:
                response = self.api.call(token, "sendMessage",
                                         {"chat_id": target["chat_id"], "text": part,
                                          **({"parse_mode": parse_mode} if parse_mode else {})})
                ids.append(str(response["message_id"]))
        except BotApiError as exc:
            status = "unknown" if exc.uncertain else "partial" if ids else "failed"
            if ids and exc.uncertain:
                status = "partial"
            return self.store.finish(record["delivery_id"], status, ids,
                                     exc.code, exc.error_code, exc.description)
        return self.store.finish(record["delivery_id"], "accepted", ids)

    def send_interactive(self, destination: str, text: str, event_type: str,
                         context: str, choices: list[dict],
                         idempotency_key: str, policy: str = "once",
                         expires_in_seconds: int = 3600, parse_mode: str | None = None,
                         row_layout: list[int] | None = None) -> dict:
        """Send one interactive message; only a confirmed delivery activates its choices."""
        if (not isinstance(event_type, str) or not EVENT_TYPE.fullmatch(event_type)
                or event_type == "text"):
            raise DeliveryError("Invalid interactive event type; text is reserved")
        if not isinstance(context, str) or not 1 <= len(context) <= 1024:
            raise DeliveryError("Interactive context must be 1-1024 characters")
        if not isinstance(choices, list) or not 2 <= len(choices) <= 8:
            raise DeliveryError("Provide 2-8 choices")
        ids = set()
        for choice in choices:
            if (not isinstance(choice, dict) or not {"id", "label"} <= set(choice)
                    or set(choice) - {"id", "label", "style"}
                    or ("style" in choice and choice["style"] not in ("success", "danger", "primary"))
                    or not isinstance(choice["id"], str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", choice["id"])
                    or choice["id"] in ids or not isinstance(choice["label"], str)
                    or not choice["label"].strip() or units(choice["label"]) > 64):
                raise DeliveryError("Invalid or duplicate interactive choice")
            ids.add(choice["id"])
        if row_layout is None:
            row_layout = [1] * len(choices)
        elif (not isinstance(row_layout, list) or not 1 <= len(row_layout) <= len(choices)
                or any(type(n) is not int or not 1 <= n <= len(choices) for n in row_layout)
                or sum(row_layout) != len(choices)):
            raise DeliveryError("row_layout must contain positive row sizes summing to the number of choices")
        if policy not in ("once", "per_sender"):
            raise DeliveryError("Invalid response policy")
        if type(expires_in_seconds) is not int or not 1 <= expires_in_seconds <= 604800:
            raise DeliveryError("Interactive expiry must be 1-604800 seconds")
        if not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 180:
            raise DeliveryError("Interactive idempotency key required")
        parts = format_parts(text, parse_mode)
        if len(parts) != 1:
            raise DeliveryError("Interactive text must fit in one Telegram message")
        config = {"event_type": event_type, "context": context, "choices": choices,
                  "policy": policy,
                  "expires_in_seconds": expires_in_seconds}
        # Omitted and explicit legacy layout have the original fingerprint.
        if row_layout != [1] * len(choices):
            config["row_layout"] = row_layout
        private_choices = [{**choice, "token": secrets.token_urlsafe(16)} for choice in choices]
        with self._delivery_lock:
            target, token = self.store.active_target(destination)
            if target["chat_type"] != "private":
                raise DeliveryError("Interactive destination must be an inbound-enabled private chat")
            # Keep the T2 request fingerprint compatible with existing private
            # sends. The store checks and snapshots the actual grant atomically.
            config["sender_ids"] = [target["chat_id"]]
            record, first = self.store.begin(
                destination, "interactive", {"text": text, "parse_mode": parse_mode, **config},
                idempotency_key, target["binding_id"], {**config, "choices": private_choices})
            if not first:
                return record
            request_id = record["delivery_id"]
            buttons = [{"text": c["label"], "callback_data": f"i:{request_id}:{c['token']}",
                        **({"style": c["style"]} if "style" in c else {})}
                       for c in private_choices]
            keyboard = []
            index = 0
            for size in row_layout:
                keyboard.append(buttons[index:index + size])
                index += size
            try:
                response = self.api.call(token, "sendMessage", {
                    "chat_id": target["chat_id"], "text": parts[0],
                    "reply_markup": {"inline_keyboard": keyboard},
                    **({"parse_mode": parse_mode} if parse_mode else {})})
                if (not isinstance(response, dict) or type(response.get("message_id")) is not int
                        or response["message_id"] <= 0 or not isinstance(response.get("chat"), dict)
                        or str(response["chat"].get("id")) != target["chat_id"]):
                    raise BotApiError("telegram_invalid_response", uncertain=True)
            except BotApiError as exc:
                return self.store.finish(request_id, "unknown" if exc.uncertain else "failed",
                                         [], exc.code, exc.error_code, exc.description)
            return self.store.finish(request_id, "accepted", [str(response["message_id"])])

    def record_callback_update(self, bot_id: str, update_id: int, callback: dict) -> tuple[str, dict | None]:
        # A click can arrive before sendMessage's response is persisted. Wait
        # for the in-process delivery attempt to settle, then validate in SQLite.
        started = perf_counter()
        with self._delivery_lock:
            acquired = perf_counter()
            try:
                return self.store.record_callback_update(bot_id, update_id, callback)
            finally:
                timing_log.info("Telegram callback persistence lock_wait_ms=%.1f durable_ms=%.1f",
                                (acquired - started) * 1000, (perf_counter() - acquired) * 1000)

    def complete_interactive_message(self, token: str, receipt: dict, message: dict) -> None:
        """Best-effort UX only, called after commit and Telegram callback ACK.

        Telegram supplies the original rendered text and UTF-16 entities.
        Append literal text without a parse mode, preserving entity offsets.
        Never reconstruct formatting or truncate an existing message.
        """
        target = {"chat_id": receipt["chat_id"], "message_id": receipt["message_id"],
                  "reply_markup": {"inline_keyboard": []}}
        try:
            original = message.get("text")
            entities = message.get("entities", [])
            stamp = receipt["received_at"][:19].replace("T", " ") + " UTC"
            suffix = f"\n\nResponse: {receipt['label']}\n{stamp}"
            if (isinstance(original, str) and original.strip()
                    and isinstance(entities, list)
                    and units(original + suffix) <= PART_UNITS):
                payload = {**target, "text": original + suffix, "entities": entities}
                if isinstance(message.get("link_preview_options"), dict):
                    payload["link_preview_options"] = message["link_preview_options"]
                self.api.call(token, "editMessageText", payload)
                return
            logger.warning("Interactive response footer unavailable; removing keyboard only")
        except Exception:
            # No content, bot credentials or remote exception details in logs.
            logger.warning("Interactive response text edit failed; removing keyboard only")
        try:
            self.api.call(token, "editMessageReplyMarkup", target)
        except Exception:
            logger.warning("Interactive response keyboard removal failed")
