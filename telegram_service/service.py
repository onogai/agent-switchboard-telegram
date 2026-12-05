"""Telegram operations: register bots and chat aliases, send messages, accept choices."""
from __future__ import annotations

import logging
import re
import secrets
from threading import RLock
from time import perf_counter

from .bot_api import BotApi, BotApiError
from .store import TelegramAddonError, Store, ITEM_TYPE
from .formatting import format_parts, split_text, utf16_units, PART_UNITS

logger = logging.getLogger(__name__)
timing_log = logging.getLogger("uvicorn.error.telegram.receiver")

class TelegramService:
    def __init__(self, store: Store, api: BotApi | None = None):
        self.store = store
        self.api = api or BotApi()
        # Serialize outbound attempts, rebind and callback validation within the service.
        self._send_lock = RLock()

    def register_bot(self, token: str, label: str) -> dict:
        if not isinstance(token, str) or not isinstance(label, str):
            raise TelegramAddonError("Invalid bot credentials")
        result = self.api.call(token, "getMe")
        return self.store.add_bot(str(result["id"]), result.get("username", ""), label, token)

    def register_chat_alias(self, alias: str, bot_id: str, chat_id: str,
                             label: str) -> dict:
        token = self.store.bot_token(bot_id)
        result = self.api.call(token, "getChat", {"chat_id": chat_id})
        actual = str(result["id"])
        if actual != chat_id:
            raise TelegramAddonError("Telegram returned a different chat ID")
        with self._send_lock:
            return self.store.add_chat_alias(alias, bot_id, actual, label, result["type"])

    def delete_chat_alias(self, alias: str, expected_binding_id: str) -> dict:
        with self._send_lock:
            return self.store.delete_chat_alias(alias, expected_binding_id)

    def rebind_chat_alias(self, alias: str, expected_binding_id: str,
                           bot_id: str, chat_id: str, label: str) -> dict:
        token = self.store.bot_token(bot_id)
        result = self.api.call(token, "getChat", {"chat_id": chat_id})
        if str(result["id"]) != chat_id:
            raise TelegramAddonError("Telegram returned a different chat ID")
        with self._send_lock:
            return self.store.rebind_chat_alias(
                alias, expected_binding_id, bot_id, chat_id, result["type"], label)

    def send(self, chat_alias: str, text: str, idempotency_key: str | None = None,
             parse_mode: str | None = None) -> dict:
        with self._send_lock:
            return self._send_locked(chat_alias, text, idempotency_key, parse_mode)

    def _send_locked(self, chat_alias: str, text: str, idempotency_key: str | None = None,
                     parse_mode: str | None = None) -> dict:
        parts = format_parts(text, parse_mode)
        alias_record, token = self.store.active_chat_alias(chat_alias)
        record, first = self.store.begin_send(chat_alias, "send",
                                         {"text": text, **({"parse_mode": parse_mode} if parse_mode else {})}, idempotency_key,
                                         alias_record["binding_id"])
        if not first:
            return record
        ids = []
        try:
            for part in parts:
                response = self.api.call(token, "sendMessage",
                                         {"chat_id": alias_record["chat_id"], "text": part,
                                          **({"parse_mode": parse_mode} if parse_mode else {})})
                ids.append(str(response["message_id"]))
        except BotApiError as exc:
            status = "unknown" if exc.uncertain else "partial" if ids else "failed"
            if ids and exc.uncertain:
                status = "partial"
            return self.store.finish_send(record["send_id"], status, ids,
                                     exc.code, exc.error_code, exc.description)
        return self.store.finish_send(record["send_id"], "accepted", ids)

    def send_choices(self, chat_alias: str, text: str, response_type: str,
                         reference: str, choices: list[dict],
                         idempotency_key: str,
                         expires_in_seconds: int = 3600, parse_mode: str | None = None,
                         row_layout: list[int] | None = None) -> dict:
        """Send one message with choices; only an accepted send enables answers."""
        if (not isinstance(response_type, str) or not ITEM_TYPE.fullmatch(response_type)
                or response_type == "text"):
            raise TelegramAddonError("Invalid response type; text is reserved")
        if not isinstance(reference, str) or not 1 <= len(reference) <= 1024:
            raise TelegramAddonError("Choice reference must be 1-1024 characters")
        if not isinstance(choices, list) or not 2 <= len(choices) <= 8:
            raise TelegramAddonError("Provide 2-8 choices")
        ids = set()
        for choice in choices:
            if (not isinstance(choice, dict) or not {"id", "label"} <= set(choice)
                    or set(choice) - {"id", "label", "style"}
                    or ("style" in choice and choice["style"] not in ("success", "danger", "primary"))
                    or not isinstance(choice["id"], str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", choice["id"])
                    or choice["id"] in ids or not isinstance(choice["label"], str)
                    or not choice["label"].strip() or utf16_units(choice["label"]) > 64):
                raise TelegramAddonError("Invalid or duplicate choice")
            ids.add(choice["id"])
        if row_layout is None:
            row_layout = [1] * len(choices)
        elif (not isinstance(row_layout, list) or not 1 <= len(row_layout) <= len(choices)
                or any(type(n) is not int or not 1 <= n <= len(choices) for n in row_layout)
                or sum(row_layout) != len(choices)):
            raise TelegramAddonError("row_layout must contain positive row sizes summing to the number of choices")
        if type(expires_in_seconds) is not int or not 1 <= expires_in_seconds <= 604800:
            raise TelegramAddonError("Choice expiry must be 1-604800 seconds")
        if not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 180:
            raise TelegramAddonError("Choice message idempotency key required")
        parts = format_parts(text, parse_mode)
        if len(parts) != 1:
            raise TelegramAddonError("Choice message text must fit in one Telegram message")
        # The current API is deliberately single-answer. Preserve the legacy
        # fingerprint encoding so old sends (including per_sender) never resend.
        fingerprint_payload = {"event_type": response_type, "context": reference,
                               "choices": choices, "policy": "once",
                               "expires_in_seconds": expires_in_seconds}
        if row_layout != [1] * len(choices):
            fingerprint_payload["row_layout"] = row_layout
        private_choices = [{**choice, "token": secrets.token_urlsafe(16)} for choice in choices]
        with self._send_lock:
            alias_record, token = self.store.active_chat_alias(chat_alias)
            if alias_record["chat_type"] != "private":
                raise TelegramAddonError("Choice messages require an enabled private chat inbox")
            fingerprint_payload["sender_ids"] = [alias_record["chat_id"]]
            record, first = self.store.begin_send(
                chat_alias, "choices", {"text": text, "parse_mode": parse_mode, **fingerprint_payload},
                idempotency_key, alias_record["binding_id"],
                {"item_type": response_type, "reference": reference, "choices": private_choices,
                 "expires_in_seconds": expires_in_seconds})
            if not first:
                return record
            choice_message_id = record["send_id"]
            buttons = [{"text": c["label"], "callback_data": f"i:{choice_message_id}:{c['token']}",
                        **({"style": c["style"]} if "style" in c else {})}
                       for c in private_choices]
            keyboard = []
            index = 0
            for size in row_layout:
                keyboard.append(buttons[index:index + size])
                index += size
            try:
                response = self.api.call(token, "sendMessage", {
                    "chat_id": alias_record["chat_id"], "text": parts[0],
                    "reply_markup": {"inline_keyboard": keyboard},
                    **({"parse_mode": parse_mode} if parse_mode else {})})
                if (not isinstance(response, dict) or type(response.get("message_id")) is not int
                        or response["message_id"] <= 0 or not isinstance(response.get("chat"), dict)
                        or str(response["chat"].get("id")) != alias_record["chat_id"]):
                    raise BotApiError("telegram_invalid_response", uncertain=True)
            except BotApiError as exc:
                return self.store.finish_send(choice_message_id, "unknown" if exc.uncertain else "failed",
                                         [], exc.code, exc.error_code, exc.description)
            return self.store.finish_send(choice_message_id, "accepted", [str(response["message_id"])])

    def record_callback_update(self, bot_id: str, update_id: int, callback: dict) -> tuple[str, dict | None]:
        # A click can arrive before sendMessage's response is persisted. Wait
        # for the in-process send to finish, then validate in SQLite.
        started = perf_counter()
        with self._send_lock:
            acquired = perf_counter()
            try:
                return self.store.record_callback_update(bot_id, update_id, callback)
            finally:
                timing_log.info("Telegram callback persistence lock_wait_ms=%.1f durable_ms=%.1f",
                                (acquired - started) * 1000, (perf_counter() - acquired) * 1000)

    def show_answer(self, token: str, answer: dict, message: dict) -> None:
        """Best-effort UX only, called after commit and Telegram callback ACK.

        Telegram supplies the original rendered text and UTF-16 entities.
        Append literal text without a parse mode, preserving entity offsets.
        Never reconstruct formatting or truncate an existing message.
        """
        message_address = {"chat_id": answer["chat_id"], "message_id": answer["message_id"],
                  "reply_markup": {"inline_keyboard": []}}
        try:
            original = message.get("text")
            entities = message.get("entities", [])
            stamp = answer["received_at"][:19].replace("T", " ") + " UTC"
            suffix = f"\n\nResponse: {answer['label']}\n{stamp}"
            if (isinstance(original, str) and original.strip()
                    and isinstance(entities, list)
                    and utf16_units(original + suffix) <= PART_UNITS):
                payload = {**message_address, "text": original + suffix, "entities": entities}
                if isinstance(message.get("link_preview_options"), dict):
                    payload["link_preview_options"] = message["link_preview_options"]
                self.api.call(token, "editMessageText", payload)
                return
            logger.warning("Choice answer footer unavailable; removing keyboard only")
        except Exception:
            # No content, bot credentials or remote exception details in logs.
            logger.warning("Choice answer text edit failed; removing keyboard only")
        try:
            self.api.call(token, "editMessageReplyMarkup", message_address)
        except Exception:
            logger.warning("Choice answer keyboard removal failed")
