"""Two distinct interfaces: private management HTTP and internal MCP upstream."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import os
import re
import sqlite3
from datetime import datetime, timezone, timedelta
from contextlib import asynccontextmanager
from pathlib import Path

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from starlette.applications import Starlette
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Mount, Route

from .bot_api import BotApiError
from .receiver import TelegramReceiver
from .notifier import InboxNotifier
from .service import TelegramService
from .store import TelegramAddonError, Store

_service: TelegramService | None = None
_receiver: TelegramReceiver | None = None
_notifier: InboxNotifier | None = None


def _private_secret(name: str) -> str:
    """Read file-mounted managed credentials, else legacy environment values."""
    path = os.environ.get(name + "_FILE", "")
    if path:
        return Path(path).read_text(encoding="ascii").strip()
    return os.environ.get(name, "")


def _encryption_key() -> str:
    secret = _private_secret("TELEGRAM_ENCRYPTION_KEY")
    # Managed installer provisions 48 random bytes as a 64-char URL-safe
    # secret. Derive a Fernet-compatible 32-byte key deterministically.
    # Existing 44-character Fernet keys are used unchanged during migration.
    if os.environ.get("TELEGRAM_ENCRYPTION_KEY_FILE") and len(secret) == 64:
        if not re.fullmatch(r"[A-Za-z0-9_-]{64}", secret):
            raise RuntimeError("Invalid Telegram managed encryption seed")
        return base64.urlsafe_b64encode(hashlib.sha256(secret.encode("ascii")).digest()).decode("ascii")
    return secret


def _receiver_gate_open() -> bool:
    gate = os.environ.get("TELEGRAM_RECEIVER_GATE_FILE", "")
    if not gate:
        return True  # Legacy deployment has no gate and stays unchanged.
    file = Path(gate)
    return file.is_file() and not file.is_symlink()


def _receiver_enabled() -> bool:
    flag = os.environ.get("TELEGRAM_RECEIVER_ENABLED", "1").strip()
    if flag not in {"0", "1"}:
        raise RuntimeError("TELEGRAM_RECEIVER_ENABLED must be 0 or 1")
    return flag == "1"


def get_service() -> TelegramService:
    global _service
    if _service is None:
        _service = TelegramService(Store(
            Path(os.environ.get("TELEGRAM_DB_PATH", "/data/telegram.sqlite3")),
            _encryption_key(),
        ))
    return _service


def get_receiver() -> TelegramReceiver:
    global _receiver
    service = get_service()
    if _receiver is None or _receiver.service is not service:
        _receiver = TelegramReceiver(service)
    return _receiver


def get_notifier() -> InboxNotifier:
    global _notifier
    store = get_service().store
    if _notifier is None or _notifier.store is not store:
        _notifier = InboxNotifier(store)
    return _notifier


async def receiver_loop():
    while True:
        try:
            if await asyncio.to_thread(get_receiver().poll_once, _receiver_gate_open):
                continue  # getUpdates already waits when there is no work.
        except Exception:
            pass  # Polling is best effort; sending is independent.
        await asyncio.sleep(5)  # Only idle/disabled, conflicts, full inbox or errors.


async def list_chat_aliases() -> dict:
    """List configured enabled chat aliases and inbox availability."""
    return {"chat_aliases": [
        {"alias": d["alias"], "label": d["label"], "chat_type": d["chat_type"],
         "inbox_enabled": d["inbox_enabled"]}
        for d in await asyncio.to_thread(get_service().store.list_chat_aliases, True)
    ]}


async def telegram_send(chat_alias: str, text: str, idempotency_key: str | None = None,
                        parse_mode: str | None = None) -> dict:
    """Send plain text or Telegram HTML (parse_mode="HTML") to an enabled chat alias."""
    try:
        send_result = await asyncio.to_thread(get_service().send, chat_alias, text,
                                           idempotency_key, parse_mode)
    except TelegramAddonError as exc:
        # Expected send rejections are safe to expose as MCP tool errors.
        raise ToolError(str(exc)) from None
    # Physical chat identifiers belong to Admin history, not agent-facing MCP.
    return {key: value for key, value in send_result.items()
            if key not in {"bot_id", "chat_id", "idempotency_key"}}


async def telegram_send_choices(chat_alias: str, text: str, response_type: str,
                                    reference: str, choices: list[dict[str, str]],
                                    idempotency_key: str,
                                    expires_in_seconds: int = 3600,
                                    parse_mode: str | None = None,
                                    row_layout: list[int] | None = None) -> dict:
    """Send choices to an inbox-enabled private chat or group. Accepts the first human answer from that chat; no business action."""
    try:
        send_result = await asyncio.to_thread(get_service().send_choices,
            chat_alias, text, response_type, reference, choices, idempotency_key,
            expires_in_seconds, parse_mode, row_layout)
    except sqlite3.Error:
        raise TelegramAddonError("Choice message storage unavailable; do not blindly resend") from None
    return {k: v for k, v in send_result.items()
            if k not in {"bot_id", "chat_id", "idempotency_key"}}


async def telegram_inbox_read(chat_alias: str | None = None, limit: int = 5,
                              item_type: str | None = None, reference: str | None = None) -> dict:
    """Read pending items from enabled inboxes. Optional exact filters combine with AND. Reading does not acknowledge items."""
    try:
        result = await asyncio.to_thread(get_service().store.read_inbox,
                                         chat_alias, limit, item_type, reference)
    except sqlite3.Error:
        raise TelegramAddonError("Inbox storage unavailable") from None
    bot_ids = result.pop("bot_ids")
    enabled = _receiver_enabled() and _receiver_gate_open()
    states = {}
    for bot_id in bot_ids:
        state = get_receiver().states.get(bot_id, {"state": "not_started"})
        if not enabled:
            state = {"state": "disabled"}
        elif state["state"] == "polling" and (
                datetime.now(timezone.utc) - datetime.fromisoformat(state["checked_at"]) > timedelta(minutes=3)):
            state = {"state": "stale"}
        states[bot_id] = state
    healthy = enabled and all(s["state"] == "polling" for s in states.values())
    if chat_alias is not None:
        receiver = states[bot_ids[0]]
    else:
        receiver = {"state": ("disabled" if not enabled else "no_active_inboxes" if not bot_ids
                              else "polling" if healthy else "unavailable"), "bots": states}
    return {"status": "ok" if healthy else "receiver_unavailable",
            "receiver": receiver, **result}


async def telegram_inbox_ack(item_ids: list[str], chat_alias: str | None = None) -> dict:
    """Acknowledge explicit successfully processed item IDs across enabled inboxes, optionally one chat alias. Safe to retry."""
    try:
        return await asyncio.to_thread(get_service().store.ack_inbox, chat_alias, item_ids)
    except sqlite3.Error:
        raise TelegramAddonError("Inbox storage unavailable") from None


async def telegram_inbox_add_webhook(chat_alias: str, webhook_url: str,
                                     item_type: str | None = None,
                                     repeat_interval_seconds: int = 60) -> dict:
    """Register an empty POST signal while matching inbox items are pending. Same inbox/type/URL updates the interval. Trusted configuration only; URL can target private services."""
    try:
        return await asyncio.to_thread(get_service().store.add_inbox_webhook,
                                       chat_alias, webhook_url, item_type, repeat_interval_seconds)
    except (TelegramAddonError, sqlite3.Error) as exc:
        raise ToolError(str(exc) if isinstance(exc, TelegramAddonError) else "Inbox storage unavailable") from None


async def telegram_inbox_list_webhooks(chat_alias: str | None = None) -> dict:
    """List configured inbox webhooks, including suspended ones and last attempt since startup. URLs may contain private trigger tokens."""
    try:
        notifier = get_notifier()
        webhooks = await asyncio.to_thread(notifier.store.list_inbox_webhooks, chat_alias)
        return {"webhooks": [{**w, "last_attempt": notifier.last_result.get(w["webhook_id"])}
                             for w in webhooks]}
    except (TelegramAddonError, sqlite3.Error) as exc:
        raise ToolError(str(exc) if isinstance(exc, TelegramAddonError) else "Inbox storage unavailable") from None


async def telegram_inbox_remove_webhook(webhook_id: str) -> dict:
    """Remove an inbox webhook. Does not acknowledge or delete any inbox items. Safe to retry."""
    try:
        return await asyncio.to_thread(get_service().store.remove_inbox_webhook, webhook_id)
    except (TelegramAddonError, sqlite3.Error) as exc:
        raise ToolError(str(exc) if isinstance(exc, TelegramAddonError) else "Inbox storage unavailable") from None


mcp = FastMCP("Telegram")
mcp.tool(list_chat_aliases, annotations=ToolAnnotations(
    read_only_hint=True, destructive_hint=False, open_world_hint=False))
mcp.tool(telegram_send, annotations=ToolAnnotations(
    read_only_hint=False, destructive_hint=True, open_world_hint=False))
mcp.tool(telegram_send_choices, annotations=ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False))
mcp.tool(telegram_inbox_read, annotations=ToolAnnotations(
    read_only_hint=True, destructive_hint=False, open_world_hint=False))
mcp.tool(telegram_inbox_ack, annotations=ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False))

mcp.tool(telegram_inbox_add_webhook, annotations=ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=True))
mcp.tool(telegram_inbox_list_webhooks, annotations=ToolAnnotations(
    read_only_hint=True, destructive_hint=False, open_world_hint=False))
mcp.tool(telegram_inbox_remove_webhook, annotations=ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False))


def response(value: dict, status: int = 200):
    return JSONResponse(value, status_code=status, headers={"Cache-Control": "no-store"})


def allowed(request) -> bool:
    try:
        secret = _private_secret("TELEGRAM_ADMIN_TOKEN")
    except (OSError, UnicodeError):
        return False
    header = request.headers.get("authorization", "")
    # Never allow empty credentials, even for loopback access.
    return (len(secret) >= 32 and
            hmac.compare_digest(header, "Bearer " + secret))


async def body(request):
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise TelegramAddonError("JSON content type required")
    if int(request.headers.get("content-length", "0") or "0") > 20000:
        raise TelegramAddonError("Request too large")
    value = await request.json()
    if not isinstance(value, dict):
        raise TelegramAddonError("JSON object required")
    return value


def management(handler):
    async def guarded(request):
        if not allowed(request):
            return response({"error": "Unauthorized"}, 401)
        try:
            return response(await handler(request))
        except TelegramAddonError as exc:
            return response({"error": str(exc)}, 400)
        except BotApiError as exc:
            return response({"error": exc.code,
                             "error_code": exc.error_code,
                             "description": exc.description}, 502)
        except (KeyError, TypeError, ValueError):
            return response({"error": "Invalid request"}, 400)
        except Exception:
            return response({"error": "Telegram operation failed"}, 503)
    return guarded


async def status(request):
    service = get_service()
    return {"configured": bool(service.store.list_bots()),
            "bots": len(service.store.list_bots()),
            "chat_aliases": len(service.store.list_chat_aliases())}


async def bots(request):
    return {"bots": await asyncio.to_thread(get_service().store.list_bots)}


async def add_bot(request):
    data = await body(request)
    if set(data) != {"token", "label"}:
        raise TelegramAddonError("token and label required")
    return await asyncio.to_thread(get_service().register_bot, data["token"], data["label"])


async def toggle_bot(request):
    data = await body(request)
    if set(data) != {"enabled"}:
        raise TelegramAddonError("enabled required")
    return await asyncio.to_thread(get_service().store.set_bot,
                                   request.path_params["bot_id"], data["enabled"])


async def discovered(request):
    service = get_service()
    return {"chats": await asyncio.to_thread(service.store.discovered_chats),
            "receivers": get_receiver().states}


async def ignore_discovered(request):
    data = await body(request)
    if set(data) != {"ignored"}:
        raise TelegramAddonError("ignored required")
    return await asyncio.to_thread(
        get_service().store.set_discovered_ignored,
        request.path_params["bot_id"], request.path_params["chat_id"], data["ignored"])


async def approve_discovered(request):
    data = await body(request)
    if set(data) != {"alias", "label"}:
        raise TelegramAddonError("alias and label required")
    bot_id = request.path_params["bot_id"]
    chat_id = request.path_params["chat_id"]
    candidate = get_service().store.discovered_chat(bot_id, chat_id)
    if candidate["ignored"] or not candidate["present"] or not candidate["bot_enabled"]:
        raise TelegramAddonError("Chat is unavailable for approval")
    # Telegram getChat verifies target and identity again at approval time.
    return await asyncio.to_thread(get_service().register_chat_alias,
                                   data["alias"], bot_id, chat_id, data["label"])


async def inboxes(request):
    return await asyncio.to_thread(get_service().store.list_inboxes_for_admin)


async def delete_inbox(request):
    data = await body(request)
    if set(data) != {"confirm"} or data["confirm"] is not True:
        raise TelegramAddonError("Explicit inbox deletion confirmation required; pending items will be discarded")
    return await asyncio.to_thread(get_service().store.delete_inbox,
                                   request.path_params["inbox_id"])


async def chat_aliases(request):
    return {"chat_aliases": await asyncio.to_thread(get_service().store.list_chat_aliases)}


async def add_chat_alias(request):
    data = await body(request)
    if set(data) != {"alias", "bot_id", "chat_id", "label"}:
        raise TelegramAddonError("alias, bot_id, chat_id and label required")
    return await asyncio.to_thread(get_service().register_chat_alias,
                                   data["alias"], data["bot_id"], data["chat_id"], data["label"])


async def chat_alias_impact(request):
    return await asyncio.to_thread(get_service().store.chat_alias_impact,
                                   request.path_params["alias"])


async def delete_chat_alias(request):
    data = await body(request)
    if set(data) != {"expected_binding_id", "confirm"} or data["confirm"] is not True:
        raise TelegramAddonError("Explicit delete confirmation and binding version required")
    return await asyncio.to_thread(get_service().delete_chat_alias,
                                   request.path_params["alias"], data["expected_binding_id"])


async def rebind_chat_alias(request):
    data = await body(request)
    if set(data) != {"expected_binding_id", "bot_id", "chat_id", "label", "confirm"} or data["confirm"] is not True:
        raise TelegramAddonError("Explicit rebind confirmation and expected binding required")
    return await asyncio.to_thread(
        get_service().rebind_chat_alias,
        request.path_params["alias"], data["expected_binding_id"],
        data["bot_id"], data["chat_id"], data["label"])


async def toggle_inbox(request):
    data = await body(request)
    if not {"expected_binding_id", "enabled"} <= set(data) or set(data) - {"expected_binding_id", "enabled", "confirm"}:
        raise TelegramAddonError("expected_binding_id and enabled required")
    return await asyncio.to_thread(get_service().store.set_inbox_enabled,
        request.path_params["alias"], data["expected_binding_id"], data["enabled"],
        data.get("confirm", False))


async def toggle_chat_alias(request):
    data = await body(request)
    if set(data) != {"enabled"}:
        raise TelegramAddonError("enabled required")
    return await asyncio.to_thread(get_service().store.set_chat_alias_enabled,
                                   request.path_params["alias"], data["enabled"])


async def test_send(request):
    data = await body(request)
    if not {"chat_alias", "text", "confirm"} <= set(data) or set(data) - {"chat_alias", "text", "confirm", "parse_mode"} or data["confirm"] is not True:
        raise TelegramAddonError("Explicit test confirmation required")
    return await asyncio.to_thread(get_service().send, data["chat_alias"],
                                   data["text"], None, data.get("parse_mode"))


async def sends(request):
    return {"sends": await asyncio.to_thread(get_service().store.recent_sends, 50)}


async def health(request):
    return response({"status": "ok"})


management_routes = [
    Route("/health", health),
    Route("/internal/status", management(status)),
    Route("/internal/bots", management(bots)),
    Route("/internal/bots", management(add_bot), methods=["POST"]),
    Route("/internal/bots/{bot_id}", management(toggle_bot), methods=["PUT"]),
    Route("/internal/discovered", management(discovered)),
    Route("/internal/discovered/{bot_id}/{chat_id}", management(ignore_discovered), methods=["PUT"]),
    Route("/internal/discovered/{bot_id}/{chat_id}/approve", management(approve_discovered), methods=["POST"]),
    Route("/internal/inboxes", management(inboxes)),
    Route("/internal/inboxes/{inbox_id}/delete", management(delete_inbox), methods=["POST"]),
    Route("/internal/chat_aliases", management(chat_aliases)),
    Route("/internal/chat_aliases", management(add_chat_alias), methods=["POST"]),
    Route("/internal/chat_aliases/{alias}", management(toggle_chat_alias), methods=["PUT"]),
    Route("/internal/chat_aliases/{alias}/impact", management(chat_alias_impact)),
    Route("/internal/chat_aliases/{alias}/inbox", management(toggle_inbox), methods=["PUT"]),
    Route("/internal/chat_aliases/{alias}/delete", management(delete_chat_alias), methods=["POST"]),
    Route("/internal/chat_aliases/{alias}/rebind", management(rebind_chat_alias), methods=["POST"]),
    Route("/internal/test-send", management(test_send), methods=["POST"]),
    Route("/internal/sends", management(sends)),
]

async def ui_home(request):
    """Serve the add-on-owned panel to the trusted Manager ingress."""
    if not allowed(request):
        return response({"error": "Unauthorized"}, 401)
    html = Path(__file__).with_name("admin_ui.html").read_text(encoding="utf-8")
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


# Same management handlers, exposed only under the UI's private prefix.
# The generic Switchboard ingress forwards its Manager-authenticated requests
# here, adding the add-on's private admin token server-side.
ui_routes = [
    Route("/internal/ui/", ui_home),
    *(
        Route("/internal/ui/api" + route.path.removeprefix("/internal"),
              route.endpoint, methods=route.methods)
        for route in management_routes if route.path.startswith("/internal/")
    ),
]

mcp_app = mcp.http_app(path="/")


@asynccontextmanager
async def lifespan(app):
    get_service()  # fail early if token encryption cannot be initialized
    async with mcp_app.lifespan(mcp_app):
        tasks = []
        if _receiver_enabled():
            tasks.append(asyncio.create_task(receiver_loop()))
            tasks.append(asyncio.create_task(get_notifier().run(_receiver_gate_open)))
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


app = Starlette(routes=[*management_routes, *ui_routes, Mount("/mcp", app=mcp_app)],
                lifespan=lifespan)
