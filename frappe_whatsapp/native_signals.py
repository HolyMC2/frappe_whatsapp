"""The exact-message adapter for read and presence effects (crm conversation_signals).

The generic transport seam holds `status` and `typing_indicator` bodies because it
cannot prove whose message they mark. Here the message is proved first: CRM lends
its exact grant (conversation, account, customer, kind and the message id), the
message must be that customer's own incoming row on that account, and only then
one fixed body goes to Graph:

    {"messaging_product": "whatsapp", "status": "read", "message_id": <wamid>}
    (+ "typing_indicator": {"type": "text"} for «escribiendo…»)

It posts through `transport.raw` like every other send, so the inbound-replay hold
and the transport guard (which checks the same grant) still apply. No retry, commit
or provider-content logging; a demo account sends nothing.
"""

import json
import re
import time

import frappe

from frappe_whatsapp import transport
from frappe_whatsapp.native_outbox import GRAPH, TIMEOUT, _account, _read_json

RESPONSE_DEADLINE_SECONDS = 15
KINDS = {"typing", "read"}


def body(kind, message_id):
    """The one body Graph receives for this signal."""
    if kind not in KINDS or not isinstance(message_id, str) or not re.fullmatch(r"wamid\.[^\s]{1,249}", message_id):
        raise ValueError("signal_invalid")
    out: dict = {"messaging_product": "whatsapp", "status": "read", "message_id": message_id}
    if kind == "typing":
        out["typing_indicator"] = {"type": "text"}
    return json.dumps(out, sort_keys=True, separators=(",", ":")).encode()


def _customer_message(conversation, message_id):
    """The message is this customer's own, received on this conversation's account."""
    rows = frappe.db.get_values(
        "WhatsApp Message",
        {"message_id": message_id, "type": "Incoming"},
        ["from", "whatsapp_account"],
        as_dict=True,
    )
    return (
        len(rows) == 1
        and rows[0].get("from") == conversation.peer_id
        and rows[0].get("whatsapp_account") == conversation.account_record
    )


def send_signal(conversation, kind, message_id):
    """One read or typing effect on one exact customer message; a reason code back."""
    try:
        from crm.api.conversation_signals import require_signal

        require_signal("WhatsApp", conversation.account_id, conversation.peer_id, kind, message_id)
    except Exception:
        return "signal_authority_required"
    try:
        data = body(kind, message_id)
    except ValueError:
        return "signal_invalid"
    if not _customer_message(conversation, message_id):
        return "message_not_this_customer"
    try:
        account, token = _account(conversation.account_id)
    except Exception:
        return "account_configuration_invalid"
    if account.name != conversation.account_record:
        return "account_configuration_invalid"
    response = None
    try:
        deadline = time.monotonic() + RESPONSE_DEADLINE_SECONDS
        response = transport.raw(
            account,
            "POST",
            f"{GRAPH}/{account.version}/{conversation.account_id}/messages",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            data=data,
            timeout=TIMEOUT,
            allow_redirects=False,
            stream=True,
        )
        if not isinstance(response.status_code, int) or not 200 <= response.status_code < 300:
            return "provider_rejected" if 400 <= (response.status_code or 0) < 500 else "provider_response_uncertain"
        return "accepted" if _read_json(response, deadline).get("success") is True else "provider_response_uncertain"
    except Exception:
        return "provider_response_uncertain"
    finally:
        if response is not None:
            try:
                response.close()
            except Exception:
                pass  # releasing the socket, not an outcome
