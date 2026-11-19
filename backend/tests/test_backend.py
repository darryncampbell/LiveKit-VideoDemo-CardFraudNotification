"""Backend acceptance tests: the compliance gate, authentication, card rules, idempotency, webhooks."""

from datetime import datetime, timezone

from sqlmodel import Session, select

from app.merchants import DEMO_PURCHASES
from app import livekit_service
from app.compliance import check_call_allowed
from app.db import engine, get_settings
from app.models import Alert, AppRequest, Card, ContactAttempt, Event, utcnow

from conftest import AGENT, answer_all, authenticate, raise_alert, start_call


def card_status(client) -> str:
    return client.get("/api/dashboard/state").json()["card"]["status"]


# ------------------------------------------------------------------ compliance gate


def test_raising_an_alert_freezes_the_card(client):
    raise_alert(client)
    assert card_status(client) == "frozen"


def test_compliance_rules_are_not_enforced_in_the_demo_but_one_call_at_a_time_is(client):
    """Attempt limit, opt-out, calling window and resolved alerts are a talking point only (see compliance.py)."""
    alert_id = raise_alert(client)
    client.patch("/api/settings", json={"ignore_calling_window": False})
    client.post(f"/agent/alerts/{alert_id}/opt-out", headers=AGENT)
    for n in range(4):  # a fourth attempt, for an opted-out customer, at 3am: all allowed
        attempt = start_call(client, alert_id)
        assert attempt["attempt_no"] == n + 1
        # ...but never two at once
        r = client.post(f"/agent/alerts/{alert_id}/call-attempts", headers=AGENT)
        assert r.status_code == 409 and r.json()["reason"] == "call_already_in_progress"
        client.post(f"/agent/call-attempts/{attempt['attempt_id']}/outcome", headers=AGENT, json={"outcome": "no_answer"})
    three_am_new_york = datetime(2026, 11, 17, 8, 0, tzinfo=timezone.utc)
    with Session(engine) as session:
        assert check_call_allowed(session, session.get(Alert, alert_id), now=three_am_new_york).allowed
    client.patch("/api/settings", json={"ignore_calling_window": True})
    client.post("/api/customers/cust_001/clear-opt-out")


# ------------------------------------------------------------------ authentication


def test_agent_api_requires_the_agent_key(client):
    alert_id = raise_alert(client)
    assert client.post(f"/agent/alerts/{alert_id}/call-attempts").status_code == 401
    assert client.post(f"/agent/alerts/{alert_id}/call-attempts", headers={"X-Agent-Key": "nope"}).status_code == 401


def test_details_are_403_until_the_push_is_approved(client):
    alert_id = raise_alert(client)
    start_call(client, alert_id)
    assert client.get(f"/agent/alerts/{alert_id}", headers=AGENT).status_code == 403

    req = client.post(f"/agent/alerts/{alert_id}/auth-requests", headers=AGENT).json()
    client.post(f"/api/app/requests/{req['request_id']}/respond", json={"approve": False})
    assert client.get(f"/agent/alerts/{alert_id}", headers=AGENT).status_code == 403

    authenticate(client, alert_id)
    r = client.get(f"/agent/alerts/{alert_id}", headers=AGENT)
    assert r.status_code == 200
    body = r.json()
    assert body["card_last4"] == "4471"
    assert body["flagged_transactions"][0]["display_merchant"] == "Bluebird Café, paid through Square"


def test_authentication_ends_with_the_call(client):
    alert_id = raise_alert(client)
    attempt = start_call(client, alert_id)
    authenticate(client, alert_id)
    client.post(f"/agent/call-attempts/{attempt['attempt_id']}/outcome", headers=AGENT, json={"outcome": "dropped"})
    start_call(client, alert_id)
    assert client.get(f"/agent/alerts/{alert_id}", headers=AGENT).status_code == 403


def test_app_requests_expire(client):
    alert_id = raise_alert(client)
    start_call(client, alert_id)
    req = client.post(f"/agent/alerts/{alert_id}/auth-requests", headers=AGENT).json()
    with Session(engine) as session:
        row = session.get(AppRequest, req["request_id"])
        row.expires_at = utcnow()
        session.add(row)
        session.commit()
    r = client.post(f"/api/app/requests/{req['request_id']}/respond", json={"approve": True})
    assert r.status_code == 409 and r.json()["reason"] == "request_expired"
    assert client.get(f"/agent/app-requests/{req['request_id']}", headers=AGENT).json()["status"] == "expired"


# ------------------------------------------------------------------ unfreeze


def test_unfreeze_refused_unless_every_purchase_recognised(client):
    alert_id = raise_alert(client)
    start_call(client, alert_id)
    authenticate(client, alert_id)

    r = client.post(f"/agent/alerts/{alert_id}/unfreeze-requests", headers=AGENT)
    assert r.status_code == 409 and r.json()["reason"] == "not_every_purchase_answered"

    answer_all(client, alert_id, [True, False])
    r = client.post(f"/agent/alerts/{alert_id}/unfreeze-requests", headers=AGENT)
    assert r.status_code == 409 and r.json()["reason"] == "purchase_not_recognised"
    assert card_status(client) == "frozen"


def test_unfreeze_refused_before_authentication(client):
    alert_id = raise_alert(client)
    start_call(client, alert_id)
    r = client.post(f"/agent/alerts/{alert_id}/unfreeze-requests", headers=AGENT)
    assert r.status_code == 403


def test_card_unfrozen_only_after_app_approval(client):
    alert_id = raise_alert(client)
    start_call(client, alert_id)
    authenticate(client, alert_id)
    answer_all(client, alert_id, True)

    req = client.post(f"/agent/alerts/{alert_id}/unfreeze-requests", headers=AGENT).json()
    assert card_status(client) == "frozen"  # asking is not enough

    client.post(f"/api/app/requests/{req['request_id']}/respond", json={"approve": True})
    assert card_status(client) == "active"
    assert client.get(f"/agent/app-requests/{req['request_id']}", headers=AGENT).json()["status"] == "approved"


def test_denied_unfreeze_keeps_the_card_frozen(client):
    alert_id = raise_alert(client)
    start_call(client, alert_id)
    authenticate(client, alert_id)
    answer_all(client, alert_id, True)
    req = client.post(f"/agent/alerts/{alert_id}/unfreeze-requests", headers=AGENT).json()
    client.post(f"/api/app/requests/{req['request_id']}/respond", json={"approve": False})
    assert card_status(client) == "frozen"


# ------------------------------------------------------------------ idempotency


def test_unfreeze_is_applied_once(client):
    alert_id = raise_alert(client)
    start_call(client, alert_id)
    authenticate(client, alert_id)
    answer_all(client, alert_id, True)
    req = client.post(f"/agent/alerts/{alert_id}/unfreeze-requests", headers=AGENT).json()
    client.post(f"/api/app/requests/{req['request_id']}/respond", json={"approve": True})
    again = client.post(f"/api/app/requests/{req['request_id']}/respond", json={"approve": True})
    assert again.status_code == 409
    repeat = client.post(f"/agent/alerts/{alert_id}/unfreeze-requests", headers=AGENT).json()
    assert repeat["request_id"] == req["request_id"]
    with Session(engine) as session:
        unfrozen = session.exec(select(Event).where(Event.type == "card_unfrozen")).all()
    assert len(unfrozen) == 1


def test_resolve_fraud_is_idempotent(client):
    alert_id = raise_alert(client)
    start_call(client, alert_id)
    authenticate(client, alert_id)
    answer_all(client, alert_id, False)
    first = client.post(f"/agent/alerts/{alert_id}/resolve-fraud", headers=AGENT)
    second = client.post(f"/agent/alerts/{alert_id}/resolve-fraud", headers=AGENT)
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json() == {"replacement_ordered": True, "disputes_opened": 1}
    state = client.get("/api/dashboard/state").json()
    assert state["card"]["status"] == "cancelled" and state["card"]["replacement_ordered"]
    assert len(state["alert"]["disputes"]) == 1  # only the posted charge, not the declined one


def test_resolve_fraud_refused_when_everything_recognised(client):
    alert_id = raise_alert(client)
    start_call(client, alert_id)
    authenticate(client, alert_id)
    answer_all(client, alert_id, True)
    r = client.post(f"/agent/alerts/{alert_id}/resolve-fraud", headers=AGENT)
    assert r.status_code == 409 and card_status(client) == "frozen"


def test_outcome_is_idempotent(client):
    alert_id = raise_alert(client)
    attempt = start_call(client, alert_id)
    url = f"/agent/call-attempts/{attempt['attempt_id']}/outcome"
    client.post(url, headers=AGENT, json={"outcome": "completed"})
    r = client.post(url, headers=AGENT, json={"outcome": "dropped"})
    assert r.json()["outcome"] == "completed"


# ------------------------------------------------------------------ webhooks


def _signed_webhook(client, body: dict):
    import base64
    import hashlib
    import json

    from livekit import api

    from app import config

    raw = json.dumps(body)
    digest = base64.b64encode(hashlib.sha256(raw.encode()).digest()).decode()
    token = api.AccessToken(config.LIVEKIT_API_KEY, config.LIVEKIT_API_SECRET).with_sha256(digest).to_jwt()
    return client.post("/livekit/webhook", content=raw, headers={"Authorization": token})


def test_webhook_marks_a_dropped_call_without_touching_the_card(client):
    alert_id = raise_alert(client)
    attempt = start_call(client, alert_id)
    authenticate(client, alert_id)
    r = _signed_webhook(
        client,
        {"event": "participant_left", "room": {"name": attempt["room_name"]}, "participant": {"identity": f"customer-{alert_id}"}},
    )
    assert r.status_code == 200, r.text
    with Session(engine) as session:
        assert session.get(ContactAttempt, attempt["attempt_id"]).outcome == "dropped"
        assert session.get(Card, "card_001").status == "frozen"


def test_call_status_follows_webhooks_and_agent_and_only_moves_forwards(client):
    alert_id = raise_alert(client)
    attempt = start_call(client, alert_id)
    room = {"name": attempt["room_name"]}

    def status():
        return client.get("/api/dashboard/state").json()["attempts"][-1]["status"]

    def agent_status(s):
        client.post(f"/agent/alerts/{alert_id}/events", headers=AGENT, json={"type": "call_status", "data": {"status": s}})

    assert status() == "starting"
    _signed_webhook(client, {"event": "participant_joined", "room": room, "participant": {"identity": "agent-x", "kind": "AGENT"}})
    assert status() == "agent_joined"
    agent_status("dialling")
    _signed_webhook(client, {"event": "participant_joined", "room": room,
                             "participant": {"identity": f"customer-{alert_id}", "kind": "SIP", "attributes": {"sip.callStatus": "active"}}})
    assert status() == "answered"
    agent_status("dialling")  # late, out-of-order report: ignored
    assert status() == "answered"
    agent_status("talking")
    agent_status("not-a-status")  # unknown values are ignored
    assert status() == "talking"
    client.post(f"/agent/call-attempts/{attempt['attempt_id']}/outcome", headers=AGENT, json={"outcome": "completed"})
    assert status() == "ended"
    types = [e["type"] for e in client.get("/api/dashboard/state").json()["events"]]
    assert "call_status" in types


def test_wrongly_signed_webhook_is_accepted_with_a_warning(client, caplog):
    """Demo convenience: LiveKit Cloud may sign with a different API key, so a bad signature only warns."""
    import json

    alert_id = raise_alert(client)
    attempt = start_call(client, alert_id)
    body = json.dumps({"event": "room_finished", "room": {"name": attempt["room_name"]}})
    r = client.post("/livekit/webhook", content=body, headers={"Authorization": "bogus"})
    assert r.status_code == 200
    assert "signature didn't verify" in caplog.text
    assert client.get("/api/dashboard/state").json()["attempts"][-1]["outcome"] == "dropped"
    # Something that isn't a webhook event at all is still refused.
    assert client.post("/livekit/webhook", content="not json", headers={"Authorization": "bogus"}).status_code == 400


def test_unfreeze_approved_after_the_call_dropped_applies_once(client):
    """Appendix A #16: the customer hangs up straight after approving the unfreeze."""
    alert_id = raise_alert(client)
    attempt = start_call(client, alert_id)
    authenticate(client, alert_id)
    answer_all(client, alert_id, True)
    req = client.post(f"/agent/alerts/{alert_id}/unfreeze-requests", headers=AGENT).json()
    _signed_webhook(client, {"event": "room_finished", "room": {"name": attempt["room_name"]}})
    client.post(f"/api/app/requests/{req['request_id']}/respond", json={"approve": True})
    client.post(f"/api/app/requests/{req['request_id']}/respond", json={"approve": True})
    assert card_status(client) == "active"
    with Session(engine) as session:
        assert len(session.exec(select(Event).where(Event.type == "card_unfrozen")).all()) == 1


# ------------------------------------------------------------------ PII


def test_no_pii_in_room_names_metadata_or_events(client):
    alert_id = raise_alert(client)
    attempt = start_call(client, alert_id)
    authenticate(client, alert_id)
    client.post(f"/agent/alerts/{alert_id}/transfer", headers=AGENT, json={"summary": "Customer read out 4111 1111 1111 1111 by mistake"})
    client.post(f"/agent/alerts/{alert_id}/events", headers=AGENT, json={"type": "note", "data": {"text": "call me on 5555550123"}})

    assert attempt["room_name"] == f"fraud-alert-{alert_id}-1"
    meta = livekit_service.job_metadata(alert_id, 1)
    assert set(meta) == {"alert_id", "attempt_no", "test_mode", "call_mode", "banking_backend_url"}

    state = client.get("/api/dashboard/state").json()
    dump = str(state)
    assert "5555550123" not in dump and "1111 1111" not in dump and "Darryn" not in str(state["events"])
    assert state["customer"]["phone_masked"] == "•••• ••• 0123"


def test_test_scenario_setup(client):
    r = client.post("/test/scenarios/all-genuine/setup", headers=AGENT)
    assert r.status_code == 200
    body = r.json()
    assert body["job_metadata"]["test_mode"] is True
    with Session(engine) as session:
        assert get_settings(session).test_mode
    client.patch("/api/settings", json={"test_mode": False})


def test_freeze_flags_the_existing_purchases_instead_of_adding_new_ones(client):
    client.post("/api/reset", json={"currency": "GBP"})
    before = client.get("/api/app/state?customer=cust_001").json()["transactions"]
    assert sorted(t["descriptor"] for t in before) == sorted(p["descriptor"] for p in DEMO_PURCHASES)

    for _ in range(2):  # freezing twice still doesn't add anything
        r = client.post("/api/scenarios/run", json={"auto_call": False, "transactions": [
            {"descriptor": "UBER *TRIP", "amount_minor": 1840, "currency": "GBP", "flagged": False},
            {"descriptor": "GADGETHUB.COM", "amount_minor": 124900, "currency": "GBP", "flagged": True},
        ]})
        assert r.status_code == 200, r.text
    after = client.get("/api/app/state?customer=cust_001").json()["transactions"]
    assert len(after) == len(before)
    gadget = next(t for t in after if t["descriptor"] == "GADGETHUB.COM")
    assert gadget["status"] == "declined" and gadget["flagged"] and gadget["amount_display"] == "£1,249.00"
    uber = next(t for t in after if t["descriptor"] == "UBER *TRIP")
    assert uber["status"] == "posted" and not uber["flagged"]
    state = client.get("/api/dashboard/state").json()
    assert [t["descriptor"] for t in state["alert"]["transactions"]] == ["GADGETHUB.COM"]

    r = client.post("/api/scenarios/run", json={"auto_call": False, "transactions": [
        {"descriptor": "UBER *TRIP", "amount_minor": 1840, "flagged": False},
    ]})
    assert r.status_code == 422


def test_test_mode_is_switched_off_by_reset(client):
    client.patch("/api/settings", json={"test_mode": True})
    client.post("/api/reset")
    assert client.get("/api/dashboard/state").json()["settings"]["test_mode"] is False


def test_app_lists_recent_notifications_with_their_outcome(client):
    alert_id = raise_alert(client)
    start_call(client, alert_id)
    req = client.post(f"/agent/alerts/{alert_id}/auth-requests", headers=AGENT).json()
    client.post(f"/api/app/requests/{req['request_id']}/respond", json={"approve": False})
    client.post(f"/agent/alerts/{alert_id}/auth-requests", headers=AGENT)
    notes = client.get("/api/app/state?customer=cust_001").json()["notifications"]
    assert [(n["kind"], n["status"]) for n in notes][:2] == [("authenticate", "pending"), ("authenticate", "denied")]


def test_reset_uses_the_requested_currency(client):
    client.post("/api/reset", json={"currency": "GBP"})
    app = client.get("/api/app/state?customer=cust_001").json()
    assert app["transactions"] and all(t["amount_display"].startswith("£") for t in app["transactions"])


def test_call_mode_setting_reaches_the_job_metadata(client, monkeypatch):
    from app import livekit_service

    dispatched = {}

    async def fake_dispatch(alert_id, attempt_no, call_mode="phone"):
        dispatched["metadata"] = livekit_service.job_metadata(alert_id, attempt_no, call_mode=call_mode)
        return livekit_service.room_name_for(alert_id, attempt_no), "RM_fakeSid123"

    monkeypatch.setattr(livekit_service, "dispatch_fraud_agent", fake_dispatch)
    monkeypatch.setattr(livekit_service, "is_configured", lambda: True)
    r = client.patch("/api/settings", json={"call_mode": "web"})
    assert r.json()["call_mode"] == "web", r.text
    assert client.patch("/api/settings", json={"call_mode": "carrier-pigeon"}).status_code == 422
    alert_id = raise_alert(client)
    assert client.post(f"/api/alerts/{alert_id}/call-now").status_code == 200
    assert dispatched["metadata"]["call_mode"] == "web"
    assert "phone" not in str(dispatched["metadata"]).replace("call_mode", "")  # no phone number either

    # The room ID from the dispatch reaches the event log, the attempt, and the console link settings.
    attempt = start_call(client, alert_id)
    state = client.get("/api/dashboard/state").json()
    dispatched_event = next(e for e in state["events"] if e["type"] == "agent_dispatched")
    assert dispatched_event["data"]["room_sid"] == "RM_fakeSid123"
    assert state["attempts"][-1]["room_sid"] == "RM_fakeSid123" and attempt["room_name"] == state["attempts"][-1]["room_name"]
    assert "project_id" in state["agent_console"]
    client.patch("/api/settings", json={"call_mode": "phone"})


def test_older_database_gets_new_columns():
    from sqlalchemy import inspect, text

    from app.db import add_missing_columns, engine

    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE settings DROP COLUMN call_mode"))
        conn.execute(text("ALTER TABLE contactattempt DROP COLUMN room_sid"))
    add_missing_columns()
    assert "room_sid" in {c["name"] for c in inspect(engine).get_columns("contactattempt")}
    assert "call_mode" in {c["name"] for c in inspect(engine).get_columns("settings")}


def test_scrub_keeps_our_ids_but_removes_numbers():
    from app.formatting import scrub

    assert scrub("fraud-alert-alt_1c0402-1") == "fraud-alert-alt_1c0402-1"
    assert scrub("room RM_sTrvKu12345") == "room RM_sTrvKu12345"
    assert scrub("call me on 5555550123 about alt_123456") == "call me on [redacted] about alt_123456"
    assert scrub("4111 1111 1111 1111") == "[redacted]"



def test_room_sweeper_closes_attempts_whose_room_has_gone(client):
    """No room_finished webhook arrived, but LiveKit no longer lists the room: the attempt is dropped."""
    from sqlmodel import Session

    from app.db import engine
    from app.room_sweeper import close_attempts_for_missing_rooms

    alert_id = raise_alert(client)
    room = start_call(client, alert_id)["room_name"]
    with Session(engine) as session:
        assert close_attempts_for_missing_rooms(session, [room], live_rooms={room}) == 0  # still live
        assert close_attempts_for_missing_rooms(session, [room], live_rooms=set()) == 1
        assert close_attempts_for_missing_rooms(session, [room], live_rooms=set()) == 0  # first write wins
    attempt = client.get("/api/dashboard/state").json()["attempts"][-1]
    assert attempt["outcome"] == "dropped" and attempt["status"] == "ended"


def test_agent_gets_where_each_purchase_happened_after_authentication(client):
    alert_id = raise_alert(client)
    start_call(client, alert_id)
    assert client.get(f"/agent/alerts/{alert_id}", headers=AGENT).status_code == 403  # nothing before the app approval
    authenticate(client, alert_id)
    txns = {t["descriptor"]: t for t in client.get(f"/agent/alerts/{alert_id}", headers=AGENT).json()["flagged_transactions"]}
    assert "about" not in txns["SQ *BLUEBIRD CAFE"]  # banks give a merchant name, not a description
    assert "Portland" in txns["SQ *BLUEBIRD CAFE"]["where"]  # in person: a store address
    assert txns["GADGETHUB.COM"]["where"] == "online, at gadgethub.com"


def test_every_simulation_scenario_has_a_backend_setup():
    """agent/simulations/*.yaml name a backend set-up in `userdata.scenario`; each must exist in test_api.SCENARIOS."""
    import re
    from pathlib import Path

    from app.routes.test_api import SCENARIOS

    sim_dir = Path(__file__).resolve().parents[2] / "agent" / "simulations"
    names = set()
    for f in sim_dir.glob("*.yaml"):
        names |= set(re.findall(r"^\s+scenario:\s*([a-z0-9-]+)\s*$", f.read_text(), re.MULTILINE))
    assert names, "no scenarios found"
    assert names <= set(SCENARIOS), f"no backend set-up for {sorted(names - set(SCENARIOS))}"
