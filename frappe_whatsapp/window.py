"""The customer-service window of ONE business number, from authenticated evidence."""

from __future__ import annotations

import re
import time

import frappe

from frappe_whatsapp import identity

WINDOW_SECONDS = 24 * 60 * 60
RECEIPT = "Meta Webhook Receipt"

# The receipt's own authenticated provider timestamp, never its insertion time.
_PREDICATE = """provider='WhatsApp' AND account_id=%s AND app_id=%s
	AND event_type='message' AND state='Processed'
	AND <sender>
	AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.change.value.messages[0].timestamp')) REGEXP '^[0-9]{1,12}$'
	AND CAST(JSON_UNQUOTE(JSON_EXTRACT(payload,'$.change.value.messages[0].timestamp')) AS UNSIGNED)>%s
	AND CAST(JSON_UNQUOTE(JSON_EXTRACT(payload,'$.change.value.messages[0].timestamp')) AS UNSIGNED)<=%s
"""
_BY_PHONE = "JSON_UNQUOTE(JSON_EXTRACT(payload,'$.change.value.messages[0].from'))=%s"
_BY_USER_ID = "JSON_UNQUOTE(JSON_EXTRACT(payload,'$.change.value.messages[0].from_user_id'))=%s"
_STAMP = "CAST(JSON_UNQUOTE(JSON_EXTRACT(payload,'$.change.value.messages[0].timestamp')) AS UNSIGNED)"


def peer_candidates(number) -> list[str]:
	"""Exact provider spellings for international digits, or the one of a user id; [] when neither."""
	if identity.is_user_id(number):
		return [number]
	digits = re.sub(r"\D", "", str(number or ""))
	if not 8 <= len(digits) <= 15:
		return []
	if len(digits) == 12 and digits.startswith("52"):
		return [digits, "521" + digits[2:]]
	if len(digits) == 13 and digits.startswith("521"):
		return ["52" + digits[3:], digits]
	return [digits]


def evidence(phone_id, app_id, peer, *, now=None, lock=False):
	"""The latest processed inbound from `peer` to this number inside the window."""
	if not (phone_id and app_id and (identity.is_user_id(peer) or isinstance(peer, str) and peer.isdigit())):
		return None
	if not frappe.db.exists("DocType", RECEIPT):
		return None
	now = int(time.time() if now is None else now)
	sender, names = _sender(phone_id, peer)
	predicate = _PREDICATE.replace("<sender>", sender)
	params = (str(phone_id), str(app_id), *names, now - WINDOW_SECONDS, now)
	rows = frappe.db.sql(
		f"SELECT name, {_STAMP} AS ts FROM `tabMeta Webhook Receipt` WHERE {predicate} ORDER BY ts DESC LIMIT 1",
		params,
		as_dict=True,
	)
	if not rows:
		return None
	if lock and not frappe.db.sql(
		f"SELECT name FROM `tabMeta Webhook Receipt` WHERE name=%s AND {predicate} LIMIT 1 FOR UPDATE",
		(rows[0].name, *params),
	):
		return None
	return frappe._dict(receipt=rows[0].name, timestamp=int(rows[0].ts))


def _sender(phone_id, peer):
	"""(SQL, values) of the notices this customer sent. One who hides their number still wrote under the id Meta had already tied to it."""
	if identity.is_user_id(peer):
		return _BY_USER_ID, [peer]
	user_ids = identity.user_ids_of(identity.business_of(phone_id), [peer])
	return "(" + " OR ".join([_BY_PHONE, *[_BY_USER_ID] * len(user_ids)]) + ")", [peer, *user_ids]


def is_open(account, number, *, now=None, exact=False):
	"""Preview truth for one account and recipient. Never locks, never sends."""
	result = frappe._dict(open=False, peer=None, last_inbound=None, closes_at=None, reason=None)
	if isinstance(account, str):
		account = frappe.db.get_value(
			"WhatsApp Account", account, ["name", "phone_id", "app_id", "status"], as_dict=True
		)
	if not account or account.get("status") != "Active" or not account.get("phone_id") or not account.get("app_id"):
		result.reason = "account_unavailable"
		return result
	candidates = peer_candidates(number)
	if exact:
		# The native dispatcher checks the conversation's own peer only; a preview
		# for that conversation promises exactly what dispatch will admit.
		exact_peer = number if identity.is_user_id(number) else re.sub(r"\D", "", str(number or ""))
		candidates = [exact_peer] if exact_peer in candidates else []
	if not candidates:
		result.reason = "invalid_number"
		return result
	result.peer = candidates[0]
	best = None
	for peer in candidates:
		found = evidence(account.get("phone_id"), account.get("app_id"), peer, now=now)
		if found and (not best or found.timestamp > best[1].timestamp):
			best = (peer, found)
	if not best:
		result.reason = "closed"
		return result
	result.update(
		open=True,
		peer=best[0],
		last_inbound=best[1].timestamp,
		closes_at=best[1].timestamp + WINDOW_SECONDS,
	)
	return result
