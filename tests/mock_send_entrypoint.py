"""Test-only HTTP fixture, copied into a temporary CI image, never production.

Use the real BotApi adapter with its existing constructor injection point.
Only synthetic token/chat IDs are accepted; every request is recorded locally.
"""
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import uvicorn

from telegram_service import service
from telegram_service.bot_api import BotApi

JOURNAL = Path("/data/.send-fixture.jsonl")


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/botfake-token/sendMessage":
            self.send_error(400)
            return
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if payload.get("chat_id") != "123":
            self.send_error(400)
            return
        count = len(JOURNAL.read_text().splitlines()) if JOURNAL.exists() else 0
        with JOURNAL.open("a") as out:
            out.write(json.dumps(payload) + "\n")
        value = json.dumps({"ok": True, "result": {
            "message_id": 1001 + count, "chat": {"id": 123, "type": "private"}
        }}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(value)))
        self.end_headers()
        self.wfile.write(value)

    def log_message(self, *_):
        pass


if __name__ == "__main__":
    # Reject any accidental test activation against other state.
    if Path("/data/receiver.enabled").exists():
        raise RuntimeError("Test fixture requires a closed receiver gate")
    http = HTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=http.serve_forever, daemon=True).start()
    service.BotApi = lambda: BotApi(f"http://127.0.0.1:{http.server_port}")
    try:
        uvicorn.run("telegram_service.app:app", host="0.0.0.0", port=8781)
    finally:
        http.shutdown()
        http.server_close()
