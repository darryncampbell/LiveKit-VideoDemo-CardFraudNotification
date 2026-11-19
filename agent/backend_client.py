"""Thin client for the banking backend's agent API.

The agent can only ask. Every rule (authentication, unfreeze preconditions,
call limits, idempotency) is enforced by the backend.
"""

import asyncio
import ipaddress
import os
from urllib.parse import urlparse

import httpx


class BackendRefused(Exception):
    """The backend said no (403/409). `reason` is safe to tell the LLM."""

    def __init__(self, status_code: int, reason: str):
        super().__init__(f"{status_code}: {reason}")
        self.status_code = status_code
        self.reason = reason


class InvalidBackendURL(Exception):
    pass


def validate_backend_url(url: str, *, running_in_cloud: bool, allowed_hosts: str = "") -> str:
    """The agent sends X-Agent-Key to this URL, so it must be one we trust.

    - https only (http://localhost is allowed outside LiveKit Cloud, for local development)
    - if BACKEND_URL_ALLOWED_HOSTS is set, the host must match one of its entries
      (an entry like "ngrok.app" also matches "abc.ngrok.app")
    """
    if not url:
        raise InvalidBackendURL("no banking_backend_url in job metadata and BANKING_BACKEND_URL is not set")
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if not host:
        raise InvalidBackendURL("backend URL has no host")
    if parsed.username or parsed.password:
        raise InvalidBackendURL("backend URL must not contain credentials")

    is_local = host == "localhost" or _is_loopback(host)
    if parsed.scheme == "http" and is_local and not running_in_cloud:
        pass
    elif parsed.scheme != "https":
        raise InvalidBackendURL("backend URL must use https")

    allowed = [h.strip().lower().lstrip(".") for h in allowed_hosts.split(",") if h.strip()]
    if allowed and not is_local and not any(host == h or host.endswith("." + h) for h in allowed):
        raise InvalidBackendURL("backend host is not in BACKEND_URL_ALLOWED_HOSTS")
    return url.rstrip("/")


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class BackendUnreachable(Exception):
    """The backend URL didn't reach the banking backend: a stopped tunnel, a changed tunnel URL, or the backend is down."""


class _Transient(Exception):
    """A glitch worth one retry: a dropped connection, or ngrok reporting an incomplete response."""


# ERR_NGROK_3004: the backend returned an invalid or incomplete HTTP response (typically a dropped keep-alive
# connection between ngrok and the backend). Unlike ERR_NGROK_3200 (tunnel offline), it usually clears at once.
TRANSIENT_NGROK_ERRORS = {"ERR_NGROK_3004"}


class BackendClient:
    def __init__(self, base_url: str, agent_key: str | None = None):
        self._http = httpx.AsyncClient(
            base_url=base_url,
            headers={"X-Agent-Key": agent_key or os.environ.get("AGENT_API_KEY", "")},
            timeout=httpx.Timeout(10.0, read=30.0),
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    @property
    def base_url(self) -> str:
        return str(self._http.base_url)

    async def _request(self, method: str, path: str, *, retry: bool = True, **kwargs) -> dict:
        """One request to the backend. A transient tunnel or connection glitch is retried once, half a second later.

        ngrok occasionally reports ERR_NGROK_3004 (an incomplete response from the backend) on a request that would
        succeed a moment later, and the simulations hit it twice in 18 calls. Retrying is safe because the agent API
        is idempotent (a repeated request returns the same result); pass retry=False for the one call that isn't.
        """
        try:
            return await self._request_once(method, path, **kwargs)
        except _Transient:
            if not retry:
                raise BackendUnreachable("the backend connection failed") from None
            await asyncio.sleep(0.5)
            try:
                return await self._request_once(method, path, **kwargs)
            except _Transient as e:
                raise BackendUnreachable(str(e)) from e

    async def _request_once(self, method: str, path: str, **kwargs) -> dict:
        try:
            r = await self._http.request(method, path, **kwargs)
        except (httpx.ConnectError, httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError) as e:
            raise _Transient(f"connection failed ({type(e).__name__})") from e
        except httpx.TransportError as e:
            raise BackendUnreachable(f"can't connect ({type(e).__name__})") from e
        if code := r.headers.get("ngrok-error-code"):
            if code in TRANSIENT_NGROK_ERRORS:
                raise _Transient(f"ngrok {code}: the backend gave an incomplete response")
            # ngrok answers for an offline tunnel itself, e.g. ERR_NGROK_3200 "endpoint is offline".
            raise BackendUnreachable(f"ngrok {code}: the tunnel is offline or its URL has changed")
        if r.status_code in (403, 409):
            raise BackendRefused(r.status_code, r.json().get("reason", "refused"))
        r.raise_for_status()
        return r.json()

    # -- calls
    async def start_call_attempt(self, alert_id: str, room_name: str) -> dict:
        # Not retried: if the first request reached the backend, a repeat would be refused as call_already_in_progress.
        return await self._request(
            "POST", f"/agent/alerts/{alert_id}/call-attempts", json={"room_name": room_name}, retry=False
        )

    async def record_outcome(self, attempt_id: str, outcome: str) -> dict:
        return await self._request("POST", f"/agent/call-attempts/{attempt_id}/outcome", json={"outcome": outcome})

    # -- conversation
    async def get_alert(self, alert_id: str) -> dict:
        return await self._request("GET", f"/agent/alerts/{alert_id}")

    async def send_auth_request(self, alert_id: str) -> dict:
        return await self._request("POST", f"/agent/alerts/{alert_id}/auth-requests")

    async def get_app_request(self, request_id: str, wait: int = 0) -> str:
        body = await self._request("GET", f"/agent/app-requests/{request_id}", params={"wait": wait})
        return body["status"]

    async def record_answer(self, alert_id: str, transaction_id: str, recognised: bool, via: str) -> dict:
        return await self._request(
            "POST",
            f"/agent/alerts/{alert_id}/transactions/{transaction_id}/answer",
            json={"recognised": recognised, "via": via},
        )

    async def request_unfreeze(self, alert_id: str) -> dict:
        return await self._request("POST", f"/agent/alerts/{alert_id}/unfreeze-requests")

    async def resolve_fraud(self, alert_id: str) -> dict:
        return await self._request("POST", f"/agent/alerts/{alert_id}/resolve-fraud")

    async def opt_out(self, alert_id: str) -> dict:
        return await self._request("POST", f"/agent/alerts/{alert_id}/opt-out")

    async def record_transfer(self, alert_id: str, summary: str) -> dict:
        return await self._request("POST", f"/agent/alerts/{alert_id}/transfer", json={"summary": summary})

    async def post_event(self, alert_id: str, type: str, **data) -> None:
        try:
            await self._request("POST", f"/agent/alerts/{alert_id}/events", json={"type": type, "data": data})
        except Exception:
            pass  # audit events are best effort; never break the call for them

    # -- test mode (simulations)
    async def setup_test_scenario(self, name: str) -> dict:
        return await self._request("POST", f"/test/scenarios/{name}/setup")

    async def test_alert_state(self, alert_id: str) -> dict:
        return await self._request("GET", f"/test/alerts/{alert_id}/state")
