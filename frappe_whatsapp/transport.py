# Copyright (c) 2026, Marco and contributors
# For license information, please see license.txt

"""Single egress point for every Meta Graph API call."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Optional
from urllib.parse import urlparse

import frappe
import requests
from frappe import _
from frappe.integrations.utils import make_post_request, make_request

MODE_LIVE = "Live"
MODE_DEMO = "Demo"

#: Prefix on every synthetic message id. Deliberately greppable — if this shows
#: up in a log or a report that is supposed to describe real traffic, something
#: is reading demo data as production.
DEMO_ID_PREFIX = "wamid.demo-"


class NotConfigured(frappe.ValidationError):
	"""Raised before any HTTP happens, so no integration_request flag exists."""




def resolve_account(account: Any):
	"""Accept a WhatsApp Account name or doc; return the doc."""
	if account is None:
		return None
	if isinstance(account, str):
		if not frappe.db.exists("WhatsApp Account", account):
			return None
		return frappe.get_cached_doc("WhatsApp Account", account)
	return account


def mode_for(account: Any) -> str:
	"""Live unless the account explicitly says Demo."""
	doc = resolve_account(account)
	if not doc:
		return MODE_LIVE
	return (doc.get("mode") or MODE_LIVE).strip() or MODE_LIVE


def is_demo(account: Any) -> bool:
	return mode_for(account) == MODE_DEMO




def _demo_id(kind: str) -> str:
	return f"demo-{kind}-{uuid.uuid4().hex[:16]}"


def _demo_payload(method: str, url: str, data: Any = None) -> dict:
	"""A Meta-shaped response for a Graph endpoint, without the round trip."""
	path = (urlparse(url).path or "").rstrip("/")
	method = (method or "GET").upper()

	if path.endswith("/messages"):
		# Outbound message (text / template / media / read-receipt).
		body = _as_dict(data)
		if body.get("status") == "read":
			return {"success": True}
		return {
			"messaging_product": "whatsapp",
			"contacts": [{"input": body["recipient"], "user_id": body["recipient"]} if body.get("recipient")
				else {"input": body.get("to", ""), "wa_id": body.get("to", "")}],
			"messages": [{"id": f"{DEMO_ID_PREFIX}{uuid.uuid4().hex[:16]}"}],
		}

	if path.endswith("/calls"):
		return {"messaging_product": "whatsapp", "success": True, "calls": [{"id": f"wacid.{_demo_id('call')}"}]}

	if path.endswith("/call_permissions"):
		can = [{"action_name": name, "can_perform_action": True} for name in ("start_call", "send_call_permission_request")]
		return {"permission": {"status": "permanent"}, "actions": can}

	if path.endswith("/settings"):
		return {"success": True} if method == "POST" else {"calling": {"status": "ENABLED"}}

	if path.endswith("/subscriptions"):
		return {"success": True, "data": [{"object": "whatsapp_business_account", "callback_url": "https://example.invalid",
			"fields": [{"name": "messages"}, {"name": "calls"}]}]}

	if path.endswith("/media") or path.endswith("/uploads"):
		return {"id": _demo_id("media"), "h": _demo_id("handle")}

	# Resumable-upload FINISH: whatsapp_templates.get_session_id POSTs to
	# .../{app_id}/uploads and keeps response["id"] as a session id, then
	# get_media_id POSTs the bytes to .../{version}/{session_id} and reads
	# response["h"]. That second URL is just `/{version}/{opaque-id}` — it
	# matches no endpoint-shaped pattern, so it used to fall through to the
	# generic success below and raise KeyError 'h', breaking Demo mode for every
	# IMAGE/DOCUMENT template with a sample. Recognise the session id we minted.
	if method == "POST" and "demo-media-" in path:
		return {"id": _demo_id("media"), "h": _demo_id("handle")}

	if "message_templates" in path:
		if method == "GET":
			# Empty catalogue: a demo tenant authors its own templates and they
			# are approved locally (see WhatsAppTemplates in demo mode).
			return {"data": []}
		if method == "DELETE":
			return {"success": True}
		return {
			"id": _demo_id("tpl"),
			"status": "APPROVED",
			"category": _as_dict(data).get("category", "UTILITY"),
		}

	if "/flows" in path or path.endswith("/assets"):
		if method == "DELETE":
			return {"success": True}
		if method == "GET":
			return {"data": [], "preview": {"preview_url": "https://example.invalid/demo-flow-preview"}}
		return {"id": _demo_id("flow"), "success": True}

	if method == "GET":
		# Generic GET fallback. Carries the keys the media-fetch path in
		# utils.webhook reads unconditionally (`url`, `mime_type`) so simulated
		# inbound degrades to an empty attachment instead of a KeyError — a
		# media GET is `/{version}/{media_id}/`, which no path pattern can
		# distinguish from any other object read.
		return {"data": [], "url": "", "mime_type": ""}
	return {"success": True}


def _as_dict(data: Any) -> dict:
	if isinstance(data, dict):
		return data
	if isinstance(data, (str, bytes)):
		try:
			parsed = json.loads(data)
			return parsed if isinstance(parsed, dict) else {}
		except (ValueError, TypeError):
			return {}
	return {}


class DemoResponse:
	"""Duck-types the slice of requests.Response the call sites actually use."""

	def __init__(self, payload: dict, status_code: int = 200):
		self._payload = payload
		self.status_code = status_code
		self.headers = {"content-type": "application/json", "x-demo-mode": "1"}

	def json(self) -> dict:
		return self._payload

	@property
	def text(self) -> str:
		return json.dumps(self._payload)

	@property
	def content(self) -> bytes:
		return self.text.encode("utf-8")

	def raise_for_status(self) -> None:
		return None

	def __repr__(self) -> str:  # pragma: no cover - debugging aid
		return f"<DemoResponse {self.status_code} {self._payload!r}>"




def _guard_inbound(method):
	# Receipt leases can be recovered after a crash. Only reads may be replayed;
	# a provider submission must enter the separate durable intent lifecycle.
	if (frappe.flags.get("meta_webhook_receipt") or frappe.flags.get("meta_webhook_replay")) and method.upper() not in {"GET", "HEAD"}:
		from frappe_whatsapp.webhook_receipts import ReceiptError
		raise ReceiptError("outbound_intent_required")


def _guard_live(account_doc, url: str) -> None:
	"""Refuse a live call that cannot possibly succeed."""
	if not account_doc:
		return
	token = None
	try:
		token = account_doc.get_password("token", raise_exception=False)
	except Exception:
		token = None
	if not token:
		# NotConfigured, not a bare ValidationError: the call sites wrap their
		# send in `except Exception` and then unconditionally read
		# `frappe.flags.integration_request.json()`. This throw never reached
		# make_post_request, so that flag is unset and the read raises
		# AttributeError on None — masking the one actionable message this guard
		# exists to produce with an opaque 500. Callers re-raise this class
		# before touching the flag.
		frappe.throw(
			_(
				"WhatsApp Account {0} has no token, so it cannot send. Set the token, "
				"or switch the account to Demo mode to exercise the flow without "
				"contacting Meta."
			).format(getattr(account_doc, "name", "?")),
			exc=NotConfigured,
			title=_("WhatsApp account not configured"),
		)


def api(
	account: Any,
	method: str,
	url: str,
	*,
	headers: Optional[dict] = None,
	data: Any = None,
) -> dict:
	"""Graph call returning a parsed dict. Replaces make_post_request/make_request."""
	_guard_inbound(method or "POST")
	if is_demo(account):
		_log_demo(account, method, url, data)
		return _demo_payload(method, url, data)

	account_doc = resolve_account(account)
	_guard_live(account_doc, url)
	from frappe_whatsapp.legacy_outbox import guard_transport_send, message_headers
	with guard_transport_send(account_doc, method or "POST", url, data=data) as frozen:
		if frozen is not None:
			return _message_api(url, message_headers(headers), frozen)
		if (method or "POST").upper() == "POST":
			return make_post_request(url, headers=headers, data=data)
		return make_request(method, url, headers=headers, data=data)


def raw(account: Any, method: str, url: str, **kwargs):
	"""Graph call returning a Response-like. Replaces direct requests.* usage."""
	_guard_inbound(method or "GET")
	if is_demo(account):
		_log_demo(account, method, url, kwargs.get("data") or kwargs.get("json"))
		return DemoResponse(_demo_payload(method, url, kwargs.get("data") or kwargs.get("json")))

	account_doc = resolve_account(account)
	_guard_live(account_doc, url)
	from frappe_whatsapp.legacy_outbox import guard_transport_send, message_headers
	with guard_transport_send(account_doc, method or "GET", url, data=kwargs.get("data"),
			json_body=kwargs.get("json"), params=kwargs.get("params"), files=kwargs.get("files")) as frozen:
		if frozen is not None:
			kwargs.pop("json", None)
			kwargs["data"] = frozen
			kwargs["headers"] = message_headers(kwargs.get("headers"))
			kwargs["allow_redirects"] = False
			kwargs["timeout"] = (5, 20)
			kwargs["stream"] = True
		return requests.request((method or "GET").upper(), url, **kwargs)


def _message_api(url, headers, frozen):
	"""Message-only bounded HTTP; preserve the legacy parsed-dict interface."""
	from frappe_whatsapp.identity import recipient_of
	from frappe_whatsapp.legacy_outbox import LegacyMessageError, SafeIntegrationResponse, message_result
	frappe.flags.integration_request = SafeIntegrationResponse()
	response = None
	try:
		deadline = time.monotonic() + 30
		response = requests.request("POST", url, headers=headers, data=frozen,
			timeout=(5, 20), allow_redirects=False, stream=True)
		return message_result(response, recipient_of(json.loads(frozen)), deadline)
	except LegacyMessageError as error:
		frappe.flags.integration_request = SafeIntegrationResponse(error.reason_code)
		raise
	except Exception:
		raise LegacyMessageError("provider_response_uncertain") from None
	finally:
		if response is not None:
			try:
				response.close()
			except Exception:
				pass


def provider_error() -> dict:
	"""Meta's `error` object from the last Graph reply, or {} when no reply was read."""
	reply = frappe.flags.get("integration_request")
	if reply is None:
		return {}
	try:
		body = reply.json()
	except ValueError:
		return {}
	error = body.get("error") if isinstance(body, dict) else None
	return error if isinstance(error, dict) else {}


def post(account: Any, url: str, **kwargs) -> dict:
	return api(account, "POST", url, **kwargs)


def get(account: Any, url: str, **kwargs) -> dict:
	return api(account, "GET", url, **kwargs)


def delete(account: Any, url: str, **kwargs) -> dict:
	return api(account, "DELETE", url, **kwargs)


def _log_demo(account: Any, method: str, url: str, data: Any) -> None:
	"""Record the suppressed call."""
	doc = resolve_account(account)
	frappe.logger("frappe_whatsapp").info(
		{
			"demo_mode": True,
			"account": getattr(doc, "name", None),
			"method": (method or "GET").upper(),
			"url": url,
			"payload": _as_dict(data) or None,
		}
	)
