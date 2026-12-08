# Copyright (c) 2025, Shridhar Patil and contributors
# For license information, please see license.txt

"""Meta's WhatsApp Flows data endpoint, answered only for requests Meta signed."""

import hashlib
import json

import frappe

from frappe_whatsapp.native_outbox import FLOW_TOKEN_FIELD_MAX
from frappe_whatsapp.utils import signature

# HTTP codes Meta defines for a Flows endpoint.
CANNOT_DECRYPT = 421
TOKEN_NOT_VALID = 427
BAD_SIGNATURE = 432
ENCRYPTED_KEYS = ("encrypted_flow_data", "encrypted_aes_key", "initial_vector")
# A longer token was never stored on a WhatsApp Message, so this site never sent it.
TOKEN_MAX = FLOW_TOKEN_FIELD_MAX
LOG_TITLE = "WhatsApp Flow Endpoint"


@frappe.whitelist(allow_guest=True, methods=["POST"])
def handle_flow_request():
    """Answer one Flows endpoint request from Meta (ping, INIT, data_exchange, BACK)."""
    request = getattr(frappe, "request", None)
    if request is None or request.method != "POST":
        return _status(BAD_SIGNATURE)
    header = request.headers.get(signature._HEADER)
    if not signature.well_formed(header):
        return _status(BAD_SIGNATURE)
    body = request.get_data()
    if not isinstance(body, bytes) or not body or len(body) > signature.MAX_BODY_BYTES:
        return _status(BAD_SIGNATURE)
    accounts = signing_accounts(body, header)
    if not accounts:
        return _status(BAD_SIGNATURE)

    try:
        data = json.loads(body)
    except (ValueError, UnicodeError):
        return _status(400)
    if not isinstance(data, dict):
        return _status(400)
    if any(key in data for key in ENCRYPTED_KEYS):
        _log("EncryptedFlowRequest", None)
        return _status(CANNOT_DECRYPT)

    try:
        return _answer(data, accounts)
    except Exception as exc:
        frappe.db.rollback()
        _log(type(exc).__name__, data.get("flow_token"))
        return _status(500)


def _answer(data, accounts):
    action = data.get("action")
    if action == "ping":
        return {"data": {"status": "active"}}

    sent = sent_flow(data.get("flow_token"), accounts)
    if sent is None:
        return _status(TOKEN_NOT_VALID)

    form_data = data.get("data")
    if _is_error_notice(form_data):
        return {"data": {"acknowledged": True}}
    if action == "INIT":
        return handle_init(sent.flow_token, data.get("screen"), data)
    if action == "data_exchange":
        return handle_data_exchange(data, sent)
    if action == "BACK":
        return handle_back(data)
    return {"data": {}}


def _is_error_notice(form_data):
    """Meta reporting an error the flow showed: `data` holds only `error` and `error_message`."""
    return isinstance(form_data, dict) and "error" in form_data and set(form_data) <= {"error", "error_message"}


def handle_init(flow_token, screen_id, data):
    """Handle initial flow request."""
    # Return initial data for the first screen
    # This can be customized based on flow_token or other parameters

    return {
        "screen": screen_id or "INIT",
        "data": {}
    }


def handle_data_exchange(data, sent):
    """Keep one screen's answers for the flow `sent` (the outgoing message that carried the token)."""
    save_flow_data(sent, data.get("screen"), data.get("data") or {})
    return {
        "data": {}
    }


def handle_back(data):
    """Handle back button press."""
    return {
        "data": {}
    }


def signing_accounts(body, header):
    """Names of every live WhatsApp Account of the app whose secret signed `body`; () unless exactly one app did."""
    live = [account for account in signature._accounts()
            if account.get("status") == "Active" and (account.get("mode") or "Live") == "Live"
            and account.get("app_id")]
    apps = {str(account.app_id) for account in live
            if verify_signature(body, header, signature._secret(account))}
    if len(apps) != 1:
        return ()
    (app,) = apps
    return tuple(account.name for account in live if str(account.app_id) == app)


def sent_flow(flow_token, accounts):
    """The outgoing WhatsApp Message that carried `flow_token` from one of `accounts`, or None."""
    if not isinstance(flow_token, str) or not flow_token or len(flow_token) > TOKEN_MAX or not accounts:
        return None
    rows = frappe.get_all(
        "WhatsApp Message",
        filters={"type": "Outgoing", "flow_token": flow_token, "whatsapp_account": ["in", list(accounts)]},
        fields=["name", "whatsapp_account", "flow", "flow_token"],
        order_by="creation desc",
        limit=1,
    )
    return rows[0] if rows else None


def save_flow_data(sent, screen, form_data):
    """Merge one screen's answers into the WhatsApp Flow Data record kept for the sent flow's token."""
    if not sent or not sent.get("flow_token") or not isinstance(form_data, dict):
        return None
    if not frappe.db.exists("DocType", "WhatsApp Flow Data"):
        return None
    name = frappe.db.exists("WhatsApp Flow Data", {"flow_token": sent.flow_token})
    if not name:
        return None
    doc = frappe.get_doc("WhatsApp Flow Data", name)
    current = doc.data if isinstance(doc.data, dict) else json.loads(doc.data or "{}")
    current.update(form_data)
    doc.data = json.dumps(current)
    doc.last_screen = screen
    doc.save(ignore_permissions=True)
    return doc.name


def verify_signature(payload, header, app_secret):
    """True when `header` is Meta's `sha256=<hex>` signature of the raw `payload` under `app_secret`."""
    if isinstance(payload, str):
        payload = payload.encode()
    return bool(app_secret) and signature.is_valid(payload, header, [app_secret])


def _status(code):
    frappe.local.response["http_status_code"] = code


def _log(error_class, flow_token):
    token = hashlib.sha256(flow_token.encode()).hexdigest()[:16] if isinstance(flow_token, str) and flow_token else "-"
    frappe.log_error(title=LOG_TITLE, message=f"{error_class}; flow_token sha256 {token}")
