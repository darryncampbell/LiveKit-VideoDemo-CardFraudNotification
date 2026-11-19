import os
import sys
import tempfile
from pathlib import Path

import pytest

# Configure before the app is imported: a throwaway database and a known agent key.
_tmp = tempfile.mkdtemp()
os.environ["DATABASE_PATH"] = str(Path(_tmp) / "test.db")
os.environ["AGENT_API_KEY"] = "test-key"
os.environ["DEMO_CUSTOMER_PHONE"] = "+15555550123"
os.environ["DEMO_CUSTOMER_TIMEZONE"] = "America/New_York"  # the calling-window test assumes New York
os.environ["LIVEKIT_URL"] = ""
os.environ["LIVEKIT_API_KEY"] = "devkey"
os.environ["LIVEKIT_API_SECRET"] = "devsecret-devsecret-devsecret-devsecret"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

AGENT = {"X-Agent-Key": "test-key"}


@pytest.fixture()
def client():
    with TestClient(app) as c:
        c.post("/api/reset")
        c.patch("/api/settings", json={"ignore_calling_window": True, "test_mode": False})
        yield c


def raise_alert(client, transactions=None) -> str:
    transactions = transactions or [
        {"descriptor": "SQ *BLUEBIRD CAFE", "amount_minor": 100, "status": "posted"},
        {"descriptor": "GADGETHUB.COM", "amount_minor": 124900, "status": "declined"},
    ]
    r = client.post("/api/scenarios/run", json={"transactions": transactions, "auto_call": False})
    assert r.status_code == 200, r.text
    return r.json()["alert_id"]


def start_call(client, alert_id) -> dict:
    r = client.post(f"/agent/alerts/{alert_id}/call-attempts", headers=AGENT)
    assert r.status_code == 200, r.text
    return r.json()


def authenticate(client, alert_id) -> None:
    req = client.post(f"/agent/alerts/{alert_id}/auth-requests", headers=AGENT).json()
    r = client.post(f"/api/app/requests/{req['request_id']}/respond", json={"approve": True})
    assert r.status_code == 200, r.text


def answer_all(client, alert_id, recognised) -> list[str]:
    summary = client.get(f"/agent/alerts/{alert_id}", headers=AGENT).json()
    ids = [t["id"] for t in summary["flagged_transactions"]]
    for i, txn_id in enumerate(ids):
        value = recognised[i] if isinstance(recognised, list) else recognised
        r = client.post(
            f"/agent/alerts/{alert_id}/transactions/{txn_id}/answer", headers=AGENT, json={"recognised": value}
        )
        assert r.status_code == 200, r.text
    return ids
