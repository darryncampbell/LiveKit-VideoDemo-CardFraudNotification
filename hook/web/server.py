"""Hook page server.

Serves the hook page and one API route, GET /api/hook/token, which returns a LiveKit
access token for a new room `hook-{random}` with identity `viewer`. The token's room
configuration dispatches `hook-scam-agent` into that room.

Run:   uv run server.py        then open http://localhost:8080
"""

import json
import os
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from dotenv import load_dotenv
from livekit import api

HERE = Path(__file__).resolve().parent
load_dotenv(HERE / ".env")

AGENT_NAME = "hook-scam-agent"
# Which deployment of the agent to dispatch. Empty means production (the agent deployed to LiveKit Cloud).
# Set it to the name you pass to `lk agent dev --deployment …` to reach a local dev worker.
AGENT_DEPLOYMENT = os.getenv("AGENT_DEPLOYMENT", "")
HOST = os.getenv("HOST", "127.0.0.1")  # local only by default: the token route has no auth
PORT = int(os.getenv("PORT", "8080"))

# Only these files are served, so server.py and .env never are.
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/hook.css": ("hook.css", "text/css; charset=utf-8"),
    "/hook.js": ("hook.js", "text/javascript; charset=utf-8"),
}


def hook_token() -> dict:
    room = f"hook-{secrets.token_hex(4)}"
    token = (
        api.AccessToken(os.environ["LIVEKIT_API_KEY"], os.environ["LIVEKIT_API_SECRET"])
        .with_identity("viewer")
        .with_grants(api.VideoGrants(room_join=True, room=room, can_publish=False, can_publish_data=False))  # listen only
        .with_room_config(
            api.RoomConfiguration(agents=[api.RoomAgentDispatch(agent_name=AGENT_NAME, deployment=AGENT_DEPLOYMENT)])
        )
        .to_jwt()
    )
    return {"url": os.environ["LIVEKIT_URL"], "token": token, "room": room}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/api/hook/token":
            try:
                self._send(200, "application/json", json.dumps(hook_token()).encode())
            except KeyError as missing:
                body = json.dumps({"detail": f"{missing.args[0]} is not set in hook/web/.env"}).encode()
                self._send(503, "application/json", body)
        elif path in STATIC:
            filename, content_type = STATIC[path]
            self._send(200, content_type, (HERE / filename).read_bytes())
        else:
            self._send(404, "text/plain", b"not found")

    def _send(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    print(f"Hook page: http://{'localhost' if HOST == '127.0.0.1' else HOST}:{PORT}")
    print(f"Dispatching {AGENT_NAME} to deployment: {AGENT_DEPLOYMENT or 'production'}")
    if not all(os.getenv(k) for k in ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")):
        print("Warning: LIVEKIT_URL, LIVEKIT_API_KEY or LIVEKIT_API_SECRET is not set; tokens will fail")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
