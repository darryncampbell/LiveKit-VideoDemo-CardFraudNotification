"""Configuration, loaded from backend/.env."""

import os
from pathlib import Path

from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = BACKEND_DIR.parent
load_dotenv(BACKEND_DIR / ".env")

LIVEKIT_URL = os.getenv("LIVEKIT_URL", "")
LIVEKIT_API_KEY = os.getenv("LIVEKIT_API_KEY", "")
LIVEKIT_API_SECRET = os.getenv("LIVEKIT_API_SECRET", "")

AGENT_API_KEY = os.getenv("AGENT_API_KEY", "")
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")

DEMO_CUSTOMER_PHONE = os.getenv("DEMO_CUSTOMER_PHONE", "+15555550100")
DEMO_CUSTOMER_TIMEZONE = os.getenv("DEMO_CUSTOMER_TIMEZONE", "America/New_York")
FRAUD_TEAM_NUMBER = os.getenv("FRAUD_TEAM_NUMBER", "")

DATABASE_PATH = os.getenv("DATABASE_PATH", str(BACKEND_DIR / "demo.db"))
APP_REQUEST_TTL_SECONDS = int(os.getenv("APP_REQUEST_TTL_SECONDS", "120"))

# The agent the dashboard dispatches. "fraud-alert-agent" is the Python agent (agent/); set
# "fraud-alert-agent-node" to dispatch the Node.js port (agent-node/) instead.
FRAUD_AGENT_NAME = os.getenv("FRAUD_AGENT_NAME", "fraud-alert-agent")
# Agent deployment to dispatch to. Empty means production (the agent deployed to LiveKit Cloud).
# Set it to the name passed to `lk agent dev --deployment …` to reach a local dev worker.
AGENT_DEPLOYMENT = os.getenv("AGENT_DEPLOYMENT", "")
# Used only to build the dashboard's "Launch agent console" link. Find it in LiveKit Cloud under
# Settings > Project, or in the dashboard URL (cloud.livekit.io/projects/p_xxxx/...). Not a secret.
# "p_" opens whichever project you last used in LiveKit Cloud.
LIVEKIT_PROJECT_ID = os.getenv("LIVEKIT_PROJECT_ID") or "p_"

# The two web pages live in their own folders next to the backend.
DASHBOARD_DIR = REPO_DIR / "dashboard"
BANKING_APP_DIR = REPO_DIR / "banking-app"
