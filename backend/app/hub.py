"""WebSocket hub: pushes changes to the dashboard and to the banking app."""

import asyncio
import logging
from collections import defaultdict

from fastapi import WebSocket

log = logging.getLogger("hub")


class Hub:
    def __init__(self) -> None:
        self.dashboards: set[WebSocket] = set()
        self.apps: dict[str, set[WebSocket]] = defaultdict(set)

    async def _send(self, sockets: set[WebSocket], message: dict) -> None:
        for ws in list(sockets):
            try:
                await ws.send_json(message)
            except Exception:
                sockets.discard(ws)

    def _spawn(self, coro) -> None:
        # Called from sync code that runs inside the event loop (all routes are async).
        try:
            asyncio.get_running_loop().create_task(coro)
        except RuntimeError:
            coro.close()  # no loop (e.g. a plain unit test): nobody is listening anyway

    def to_dashboard(self, message: dict) -> None:
        self._spawn(self._send(self.dashboards, message))

    def to_app(self, customer_id: str, message: dict) -> None:
        self._spawn(self._send(self.apps[customer_id], message))

    def state_changed(self, customer_id: str | None = None) -> None:
        """Tell every page to refresh its view of the state."""
        self.to_dashboard({"type": "state_changed"})
        if customer_id:
            self.to_app(customer_id, {"type": "state_changed"})


hub = Hub()
