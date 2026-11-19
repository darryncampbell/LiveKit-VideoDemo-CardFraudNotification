"""Banking app API and WebSocket."""

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlmodel import Session

from .. import config
from ..app_requests import respond
from ..db import get_session
from ..hub import hub
from ..models import AppRequest, Customer
from ..rules import RuleViolation
from ..state import app_state

router = APIRouter()


@router.get("/api/app/state")
async def get_app_state(customer: str = "cust_001", session: Session = Depends(get_session)):
    if session.get(Customer, customer) is None:
        raise HTTPException(status_code=404, detail="customer not found")
    state = app_state(session, customer)
    state["bank_phone"] = config.FRAUD_TEAM_NUMBER  # the number on the back of the card
    return state


class RespondBody(BaseModel):
    approve: bool


@router.post("/api/app/requests/{request_id}/respond")
async def respond_to_request(request_id: str, body: RespondBody, session: Session = Depends(get_session)):
    req = session.get(AppRequest, request_id)
    if req is None:
        raise HTTPException(status_code=404, detail="request not found")
    try:
        req = respond(session, req, body.approve)
    except RuleViolation as rv:
        return JSONResponse({"reason": rv.reason}, status_code=409)
    return {"request_id": req.id, "status": req.status}


@router.websocket("/ws/app")
async def app_socket(ws: WebSocket, customer: str = "cust_001"):
    await ws.accept()
    hub.apps[customer].add(ws)
    try:
        while True:
            await ws.receive_text()  # keepalive pings from the page
    except WebSocketDisconnect:
        pass
    finally:
        hub.apps[customer].discard(ws)
