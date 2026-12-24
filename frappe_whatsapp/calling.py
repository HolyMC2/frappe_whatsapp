"""Meta's Calling API for one WhatsApp number: place, answer and end calls, ask for permission, switch calling on."""

from __future__ import annotations

import json
import re

import frappe

from frappe_whatsapp import identity, transport

GRAPH = "https://graph.facebook.com"
TIMEOUT = (5, 15)
MAX_SDP = 32 * 1024
WEBHOOK_OBJECT = "whatsapp_business_account"
WEBHOOK_FIELD = "calls"
# Meta's error codes that a person can act on; any other one is «provider_rejected».
REASONS = {
    4: "rate_limited", 10: "access_denied", 102: "authentication_failed", 190: "authentication_failed",
    200: "access_denied", 613: "rate_limited", 80007: "rate_limited", 130429: "rate_limited",
    131044: "payment_missing", 131055: "sip_on",
    138000: "calling_off", 138001: "peer_unreachable", 138002: "rate_limited", 138003: "already_on_a_call",
    138005: "rate_limited", 138006: "permission_needed", 138009: "asked_too_often", 138012: "daily_limit",
    138013: "country_unavailable", 138014: "paused_by_meta", 138015: "number_not_eligible",
    138017: "already_allowed", 138018: "webhook_missing", 138037: "daily_limit",
}


class CallingError(frappe.ValidationError):
    """Meta refused, or gave no usable answer; `reason_code` is one of REASONS' values or «provider_*»."""

    def __init__(self, reason, provider_code=None):
        self.reason_code, self.provider_code = reason, provider_code
        super().__init__(reason)


def place(account, peer: str, sdp: str) -> str:
    """Call `peer` (a number or a user id) with the browser's SDP offer; returns Meta's call id. The answer arrives by webhook."""
    reply = _call(account, {"action": "connect", **identity.address(_peer(peer)), "session": _session("offer", sdp)})
    calls = reply.get("calls")
    call_id = calls[0].get("id") if isinstance(calls, list) and calls and isinstance(calls[0], dict) else None
    if not isinstance(call_id, str) or not call_id:
        raise CallingError("provider_response_uncertain")
    return call_id


def answer(account, call_id: str, sdp: str) -> None:
    """Take an incoming call with the browser's SDP answer. Meta connects the audio on `pre_accept`, so the first words after `accept` are not cut."""
    session = _session("answer", sdp)
    _call(account, {"action": "pre_accept", "call_id": call_id, "session": session})
    _call(account, {"action": "accept", "call_id": call_id, "session": session})


def reject(account, call_id: str) -> None:
    _call(account, {"action": "reject", "call_id": call_id})


def hang_up(account, call_id: str) -> None:
    _call(account, {"action": "terminate", "call_id": call_id})


def permission(account, peer: str) -> dict:
    """Whether this customer can be called now, and whether they can be asked: {status, expires_at, can_call, can_ask}."""
    who = {"recipient" if identity.is_user_id(peer) else "user_wa_id": _peer(peer)}
    reply = _request(account, "GET", "call_permissions", params=who)
    state = reply.get("permission") if isinstance(reply.get("permission"), dict) else {}
    allowed = {
        row.get("action_name"): bool(row.get("can_perform_action"))
        for row in reply.get("actions") or [] if isinstance(row, dict)
    }
    return {
        "status": str(state.get("status") or "no_permission"),
        "expires_at": state.get("expiration_time") or state.get("expiration"),
        "can_call": allowed.get("start_call", False),
        "can_ask": allowed.get("send_call_permission_request", False),
    }


def read_settings(account) -> dict:
    """The number's `calling` settings as Meta keeps them."""
    calling = _request(account, "GET", "settings").get("calling")
    return calling if isinstance(calling, dict) else {}


def write_settings(account, calling: dict) -> None:
    """`calling` replaces only the keys it names, except `call_hours`, which Meta overwrites whole."""
    if _request(account, "POST", "settings", body={"calling": calling}).get("success") is not True:
        raise CallingError("provider_response_uncertain")


def display_number(account) -> str:
    """The number as customers see it."""
    return str(_request(account, "GET", None, params={"fields": "display_phone_number"}).get("display_phone_number") or "")


def listens(account) -> bool:
    """Whether Meta sends this app the number's calls."""
    subscription = _subscription(account)
    return bool(subscription and WEBHOOK_FIELD in _fields(subscription))


def listen(account) -> None:
    """Add the calls to the app's webhook, keeping its address and every field it already receives."""
    subscription = _subscription(account)
    if not subscription or not subscription.get("callback_url"):
        raise CallingError("webhook_missing")
    fields = _fields(subscription)
    if WEBHOOK_FIELD in fields:
        return
    verify_token = account.get("webhook_verify_token")
    if not verify_token:
        raise CallingError("webhook_missing")
    _request(account, "POST", None, app=True, body={
        "object": WEBHOOK_OBJECT, "callback_url": subscription["callback_url"],
        "verify_token": verify_token, "fields": ",".join([*fields, WEBHOOK_FIELD]),
    })


def _subscription(account) -> dict | None:
    rows = _request(account, "GET", None, app=True).get("data")
    return next((row for row in rows or [] if isinstance(row, dict) and row.get("object") == WEBHOOK_OBJECT), None)


def _fields(subscription) -> list[str]:
    return [row["name"] if isinstance(row, dict) else row for row in subscription.get("fields") or []]


def _call(account, body: dict) -> dict:
    return _request(account, "POST", "calls", body={"messaging_product": "whatsapp", **body})


def _session(kind: str, sdp: str) -> dict:
    if not isinstance(sdp, str) or not sdp.startswith("v=0") or len(sdp) > MAX_SDP:
        raise CallingError("invalid_audio_session")
    return {"sdp_type": kind, "sdp": sdp}


def _peer(value: str) -> str:
    if not identity.is_user_id(value) and (not isinstance(value, str) or not re.fullmatch(r"[0-9]{7,20}", value)):
        raise CallingError("invalid_number")
    return value


def _request(account, method: str, path: str | None, *, body=None, params=None, app=False) -> dict:
    """One call to Graph on the number, or on the app's webhook subscriptions when `app`."""
    version, node = account.get("version"), account.get("app_id" if app else "phone_id")
    if not re.fullmatch(r"v[1-9][0-9]{0,2}\.[0-9]{1,2}", str(version or "")) or not re.fullmatch(r"[0-9]{1,40}", str(node or "")):
        raise CallingError("account_incomplete")
    secret = account.get_password("app_secret" if app else "token", raise_exception=False)
    if not secret and not transport.is_demo(account):
        raise CallingError("account_incomplete")
    token = f"{node}|{secret}" if app else secret
    url = "/".join(part for part in (GRAPH, version, node, "subscriptions" if app else path) if part)
    try:
        response = transport.raw(
            account, method, url,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            json=body, params=params, timeout=TIMEOUT, allow_redirects=False)
    except frappe.ValidationError:
        raise
    except Exception:
        # The exception text can carry the URL and headers; the caller only needs that it is unknown.
        raise CallingError("provider_unreachable") from None
    return _reply(response)


def _reply(response) -> dict:
    try:
        reply = response.json()
    except (ValueError, json.JSONDecodeError):
        reply = None
    if not isinstance(reply, dict):
        raise CallingError("provider_response_uncertain")
    error = reply.get("error")
    if isinstance(error, dict):
        code = error.get("code")
        raise CallingError(REASONS.get(code, "provider_rejected"), code)
    if not 200 <= response.status_code < 300:
        raise CallingError("provider_response_uncertain")
    return reply
