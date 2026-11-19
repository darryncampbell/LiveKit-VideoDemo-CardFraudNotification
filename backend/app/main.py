"""Demo Bank: banking backend.

One process serves the API, the WebSockets and the two web pages:
  /dashboard  fraud operations dashboard   (../dashboard)
  /app        the customer's banking app   (../banking-app)
"""

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

from . import config, livekit_service
from .app_requests import expiry_loop
from .db import init_db
from .room_sweeper import sweep_loop
from .routes import agent_api, app_api, dashboard_api, livekit_routes, test_api

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("backend")


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    tasks = [asyncio.create_task(expiry_loop()), asyncio.create_task(sweep_loop())]
    if config.PUBLIC_BASE_URL:
        log.info("LiveKit webhook URL (paste into LiveKit Cloud > Settings > Webhooks): %s/livekit/webhook", config.PUBLIC_BASE_URL)
    else:
        log.warning("PUBLIC_BASE_URL is not set: agents in LiveKit Cloud won't be able to reach this backend")
    if not livekit_service.is_configured():
        log.warning("LiveKit credentials missing: agent dispatch is disabled")
    if not config.AGENT_API_KEY:
        log.warning("AGENT_API_KEY is not set: the agent API will reject every request")
    yield
    for task in tasks:
        task.cancel()


app = FastAPI(title="Demo Bank backend", lifespan=lifespan)
for module in (agent_api, app_api, dashboard_api, livekit_routes, test_api):
    app.include_router(module.router)


PAGES = {"dashboard": config.DASHBOARD_DIR, "app": config.BANKING_APP_DIR}


def _page(directory):
    async def serve():
        return FileResponse(directory / "index.html")

    return serve


for name, directory in PAGES.items():
    # /app?customer=cust_001 serves index.html; assets are referenced as /app/app.js etc.
    app.add_api_route(f"/{name}", _page(directory), methods=["GET"], include_in_schema=False)
    app.mount(f"/{name}", StaticFiles(directory=directory, html=True), name=name)


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def index():
    return """<!doctype html><meta charset="utf-8"><title>Fraud alert demo</title>
<body style="font-family:system-ui;padding:2rem;line-height:1.8">
<h1>Demo Bank: fraud alert demo</h1>
<ul><li><a href="/dashboard">Fraud operations dashboard</a></li>
<li><a href="/app?customer=cust_001">Customer banking app</a></li>
<li><a href="/docs">API docs</a></li></ul></body>"""


def run() -> None:
    import os

    import uvicorn

    # Keep idle connections open longer than the tunnel does. uvicorn's default is 5 seconds, but the ngrok agent
    # reuses idle connections for up to 90, so it sometimes sends a request on a connection uvicorn is just closing.
    # ngrok then reports ERR_NGROK_3004 (incomplete response) to the agent.
    uvicorn.run("app.main:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")), timeout_keep_alive=120)


if __name__ == "__main__":
    run()
