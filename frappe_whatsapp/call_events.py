"""The `calls` webhook: one receipt per event, handed to the apps that answer calls (hook `whatsapp_call_event`)."""

from __future__ import annotations

from datetime import datetime, timezone

import frappe
from frappe.utils import convert_utc_to_system_timezone

from frappe_whatsapp import identity
from frappe_whatsapp.webhook_receipts import CALL_EVENT, ReceiptError, digest

FIELD = "calls"
EVENT_TYPE = CALL_EVENT
HOOK = "whatsapp_call_event"
PERMISSION_HOOK = "whatsapp_call_permission"
DIRECTIONS = {"USER_INITIATED": "Incoming", "BUSINESS_INITIATED": "Outgoing"}


def atoms(value: dict):
    """(identity, value) of every event in one delivery, each carrying only itself."""
    shared = {key: item for key, item in value.items() if key not in {"calls", "statuses"}}
    for call in value.get("calls") or []:
        if not call.get("id") or call.get("event") not in {"connect", "terminate"}:
            raise ReceiptError("call_identity_missing")
        yield digest([call["id"], call["event"]]), {**shared, "calls": [call]}
    for status in value.get("statuses") or []:
        if not status.get("id") or not status.get("status"):
            raise ReceiptError("call_identity_missing")
        yield digest([status["id"], "status", status["status"]]), {**shared, "statuses": [status]}


def consume(scoped) -> dict:
    """Hand one atom to every handler, inside the receipt's transaction."""
    if len(scoped.accounts) != 1:
        raise ReceiptError("call_account_ambiguous")
    handlers = frappe.get_hooks(HOOK)
    if not handlers:
        return {"state": "Ignored", "reason_code": "no_call_handler"}
    event = describe(scoped.change["value"], account=scoped.accounts[0])
    _remember(scoped.business_id, event)
    for handler in handlers:
        frappe.get_attr(handler)(event)
    return {"state": "Processed"}


def _remember(business_id: str, event: dict) -> None:
    """A call says who the customer is as a message does: a number given now serves the chat they already have, and one given before serves this call."""
    user_id = event.get("peer_id")
    if not identity.is_user_id(user_id) or not identity.ready():
        return
    phone = event["peer"] if identity.is_phone(event["peer"]) else ""
    seen = identity.learn(business_id, user_id, phone=phone, profile_name=event["profile_name"], username=event["username"])
    if seen.number_is_new:
        identity.number_known(business_id, user_id, phone, event["profile_name"])
    event["peer"] = event["peer"] or seen.phone


def describe(value: dict, *, account: str) -> dict:
    """Meta's event in the site's words: `kind` is connect, terminate or status; times are the site's."""
    phone_id = (value.get("metadata") or {}).get("phone_number_id")
    if value.get("statuses"):
        row = value["statuses"][0]
        return {"kind": "status", "account": account, "phone_id": phone_id, "call_id": row["id"],
                "status": _word(row["status"]), "at": _moment(row.get("timestamp"))}
    call = value["calls"][0]
    direction = DIRECTIONS.get(str(call.get("direction") or "").upper())
    if not direction:
        raise ReceiptError("call_direction_unknown")
    side = "from" if direction == "Incoming" else "to"
    contact = next((c for c in value.get("contacts") or [] if isinstance(c, dict)), {})
    session = call.get("session") if isinstance(call.get("session"), dict) else {}
    error = next((e for e in value.get("errors") or call.get("errors") or [] if isinstance(e, dict)), {})
    return {
        "kind": call["event"], "account": account, "phone_id": phone_id, "call_id": call["id"],
        "direction": direction,
        # A customer with a username may hide their number: Meta then sends only their id for this business.
        "peer": call.get(side) or contact.get("wa_id") or "",
        "peer_id": call.get(f"{side}_user_id") or contact.get("user_id") or "",
        "profile_name": (contact.get("profile") or {}).get("name") or "",
        "username": (contact.get("profile") or {}).get("username") or "",
        "sdp": session.get("sdp") or "",
        "status": _word(call.get("status")), "error_code": error.get("code"),
        "at": _moment(call.get("timestamp")), "started_at": _moment(call.get("start_time")),
        "ended_at": _moment(call.get("end_time")), "duration": _seconds(call.get("duration")),
    }


def permission_reply(message: dict, *, account: str, phone_id: str) -> bool:
    """True when the message is a customer's answer to «may we call you»; the handlers hear it."""
    interactive = message.get("interactive") or {}
    if interactive.get("type") != "call_permission_reply":
        return False
    reply = interactive.get("call_permission_reply") or {}
    event = {
        "account": account, "phone_id": phone_id, "peer": message.get("from") or "",
        "peer_id": message.get("from_user_id") or "",
        "allowed": reply.get("response") == "accept", "permanent": bool(reply.get("is_permanent")),
        "until": _moment(reply.get("expiration_timestamp")),
    }
    for handler in frappe.get_hooks(PERMISSION_HOOK):
        frappe.get_attr(handler)(event)
    return True


def _word(status) -> str:
    # Meta documents a string and samples a list, in either case.
    if isinstance(status, list):
        status = status[0] if status else ""
    return str(status or "").upper()


def _seconds(value) -> int:
    try:
        return max(int(value or 0), 0)
    except (TypeError, ValueError):
        return 0


def _moment(value):
    seconds = _seconds(value)
    if not 0 < seconds < 253402214400:
        return None
    moment = convert_utc_to_system_timezone(datetime.fromtimestamp(seconds, tz=timezone.utc))
    return moment.replace(tzinfo=None)
