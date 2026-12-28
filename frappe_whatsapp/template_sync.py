"""What Meta says about the business's templates: the whole catalogue once a day, one template after each of its events, and the `whatsapp_template_changed` hook for the apps that use them."""

from __future__ import annotations

from urllib.parse import quote

import frappe
from frappe.utils import cstr, now_datetime

from frappe_whatsapp import transport

TEMPLATES = "WhatsApp Templates"
HOOK = "whatsapp_template_changed"
FIELDS = "id,name,language,status,category,quality_score,rejected_reason,components"
PAGE = 100
MAX_PAGES = 200

# Meta no longer lists it (only a whole read says so), and one the business put away: both stay on
# the record because messages point at it, and neither is APPROVED, so nobody can pick or send it.
MISSING = "MISSING"
RETIRED = "RETIRED"

STATUS_EVENT = "message_template_status_update"
QUALITY_EVENT = "message_template_quality_update"
CATEGORY_EVENT = "template_category_update"
EVENTS = frozenset({STATUS_EVENT, QUALITY_EVENT, CATEGORY_EVENT})
# What an event calls a state the catalogue names otherwise; None: the event is not a state.
EVENT_STATUS = {"REINSTATED": "APPROVED", "UNARCHIVED": "APPROVED", "FLAGGED": None}

WATCHED = ("status", "category", "quality_score")
_ROW = ("name", *WATCHED, "status_reason", "whatsapp_account", "id")
_BUTTONS = {
	"URL": "Visit Website",
	"PHONE_NUMBER": "Call Phone",
	"QUICK_REPLY": "Quick Reply",
	"FLOW": "Flow",
	"MPM": "Multi-Product Message",
	"CATALOG": "Catalog",
}


# The whole catalogue.


def daily() -> None:
	"""Scheduled. A site without a connected number does nothing."""
	report = sync()
	if report["failed"]:
		lines = "\n".join(f"{account}: {why}" for account, why in report["failed"].items())
		frappe.log_error(title="WhatsApp templates: an account was not read", message=lines)


def sync() -> dict:
	"""Read each business account whole and keep what changed. {read, failed: {account: why}, changed: [template]}; one that fails never stops the others."""
	report = {"read": [], "failed": {}, "changed": []}
	for members in _businesses():
		started = now_datetime()
		listed, whole, why = _catalogue(members)
		changes = [change for template in listed if (change := _keep(template, members))]
		if whole:
			changes += _gone(members, {cstr(t.get("id")) for t in listed}, started)
		# the next account's network call must not hold this one's rows
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- one account's read stands without the others
		if why:
			report["failed"][members[0].name] = why
		else:
			report["read"].append(members[0].name)
		for change in changes:
			report["changed"].append(change[0])
			announce(*change)
	return report


def _businesses() -> list[list]:
	"""The active accounts by WhatsApp business: numbers of one business share its templates."""
	groups: dict[str, list] = {}
	for account in frappe.get_all(
		"WhatsApp Account",
		filters={"status": "Active", "business_id": ["is", "set"]},
		fields=["name", "url", "version", "business_id"],
		order_by="is_default_outgoing desc, creation asc",
	):
		groups.setdefault(account.business_id, []).append(account)
	return list(groups.values())


def _catalogue(members) -> tuple[list, bool, str]:
	"""(the templates read, whether that is all of them, why not) with the first number of the business that answers."""
	why = ""
	for account in members:
		listed: list = []
		try:
			whole = _pages(account, listed)
			return listed, whole and bool(listed) and not transport.is_demo(account.name), ""
		except Exception as exc:
			why = _reason(exc)
			if listed:
				return listed, False, why
	return [], False, why


def _pages(account, listed: list) -> bool:
	"""Append every page to `listed`; True when the last one was reached."""
	url = f"{account.url}/{account.version}/{account.business_id}/message_templates?fields={FIELDS}&limit={PAGE}"
	after = ""
	for _page in range(MAX_PAGES):
		answer = transport.api(account.name, "GET", url + (f"&after={quote(after)}" if after else ""), headers=_headers(account.name))
		listed.extend(t for t in (answer or {}).get("data") or [] if isinstance(t, dict) and t.get("name"))
		paging = (answer or {}).get("paging") or {}
		after = cstr((paging.get("cursors") or {}).get("after"))
		if not paging.get("next") or not after:
			return True
	return False


def _headers(account: str) -> dict:
	token = frappe.get_doc("WhatsApp Account", account).get_password("token", raise_exception=False)
	return {"authorization": f"Bearer {token}", "content-type": "application/json"}


def _reason(exc) -> str:
	error = transport.provider_error()
	return cstr(error.get("error_user_msg") or error.get("message") or exc)[:300]


def _keep(template: dict, members) -> tuple | None:
	"""Write one template of the catalogue; (name, before, after) when what the business watches changed."""
	name = _row_of(template, members)
	doc = frappe.get_doc(TEMPLATES, name) if name else _new_row(template)
	before = {} if not name else {field: cstr(doc.get(field)) for field in WATCHED}
	_fill(doc, template, members)
	_write(doc)
	after = {field: cstr(doc.get(field)) for field in WATCHED}
	return (doc.name, before, after) if after != before else None


def _row_of(template: dict, members) -> str | None:
	"""The row of a template: by Meta's id, else the one of this business with its name and language (made again at Meta, or synced before the id was kept)."""
	if template.get("id") and (name := frappe.db.get_value(TEMPLATES, {"id": cstr(template["id"])}, "name")):
		return name
	same = {"actual_name": template["name"], "language_code": cstr(template.get("language"))}
	return frappe.db.get_value(
		TEMPLATES, {**same, "whatsapp_account": ["in", [m.name for m in members]]}, "name"
	) or frappe.db.get_value(TEMPLATES, {**same, "whatsapp_account": ["is", "not set"]}, "name")


def _new_row(template: dict):
	doc = frappe.new_doc(TEMPLATES)
	doc.template_name = _free_name(template["name"], cstr(template.get("language")), cstr(template.get("id")))
	return doc


def _free_name(name: str, language: str, template_id: str) -> str:
	"""`template_name` is unique on the site: the second language or number that uses a name carries its own mark, and `actual_name` keeps Meta's."""
	for candidate in (name, f"{name}__{language}"):
		if not frappe.db.exists(TEMPLATES, {"template_name": candidate}):
			return candidate
	return f"{name}__{language}__{template_id}"


def _fill(doc, template: dict, members) -> None:
	from frappe_whatsapp import template_vars

	doc.actual_name = template["name"]
	doc.language_code = template.get("language")
	doc.id = cstr(template.get("id"))
	if doc.whatsapp_account not in [m.name for m in members]:
		doc.whatsapp_account = members[0].name
	_judge(doc, template)
	doc.header_type = doc.header = doc.footer = None
	doc.set("buttons", [])
	for component in template.get("components") or []:
		kind = component.get("type")
		if kind == "HEADER":
			doc.header_type = component.get("format")
			doc.header = component.get("text")
		elif kind == "FOOTER":
			doc.footer = component.get("text")
		elif kind == "BODY":
			doc.template = component.get("text")
			examples = (component.get("example") or {}).get("body_text") or []
			if examples:
				doc.sample_values = template_vars.samples_text(examples[0])
		elif kind == "BUTTONS":
			for button in component.get("buttons") or []:
				if row := _button(button, len(doc.buttons) + 1):
					doc.append("buttons", row)
	template_vars.apply_default_mapping(doc)


def _judge(doc, template: dict) -> None:
	"""Meta's verdict: state, reason, category and quality. A template the business retired stays retired."""
	status = cstr(template.get("status"))
	if status and doc.status != RETIRED:
		if status != cstr(doc.status):
			doc.status_changed_on = now_datetime()
		doc.status = status
	reason = cstr(template.get("rejected_reason"))
	doc.status_reason = "" if reason in ("", "NONE") else reason
	if template.get("category"):
		doc.category = template["category"]
	quality = template.get("quality_score")
	doc.quality_score = cstr(quality.get("score") if isinstance(quality, dict) else quality)


def _button(button: dict, sequence: int) -> dict | None:
	kind = _BUTTONS.get(button.get("type"))
	if not kind:
		# e.g. a call permission request: the template is kept, this button has no field here
		return None
	row = {"button_type": kind, "button_label": button.get("text"), "sequence": sequence}
	if kind == "Visit Website":
		url = cstr(button.get("url"))
		example = button.get("example")
		row.update(
			website_url=url,
			url_type="Dynamic" if "{{" in url else "Static",
			example_url=",".join(example) if isinstance(example, list) else example,
		)
	elif kind == "Call Phone":
		row["phone_number"] = button.get("phone_number")
	elif kind == "Flow":
		row["flow"] = button.get("flow")
	return row


def _write(doc) -> None:
	from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates import (
		upsert_doc_without_hooks,
	)

	upsert_doc_without_hooks(doc, "WhatsApp Button", "buttons")


def _gone(members, listed: set, started) -> list[tuple]:
	"""The rows a whole read did not list. One asked for while the read ran is not among them yet."""
	changes = []
	for row in frappe.get_all(
		TEMPLATES,
		filters={
			"whatsapp_account": ["in", [m.name for m in members]],
			"id": ["is", "set"],
			"status": ["not in", [MISSING, RETIRED]],
			"creation": ["<", started],
		},
		fields=list(_ROW),
	):
		if cstr(row.id) in listed:
			continue
		before = {field: cstr(row.get(field)) for field in WATCHED}
		frappe.db.set_value(TEMPLATES, row.name, {"status": MISSING, "status_changed_on": now_datetime(), "status_reason": ""})
		changes.append((row.name, before, {**before, "status": MISSING}))
	return changes


# One template, after an event about it.


def hear(field: str, value: dict, accounts) -> None:
	"""A signed event about templates of these accounts. It writes what the event says and then asks Meta for the state now, because events may come late, twice or in another order."""
	said, template_id = _said(field, value), cstr(value.get("message_template_id"))
	if not (said and template_id):
		return
	for row in frappe.get_all(
		TEMPLATES,
		filters={"id": template_id, "whatsapp_account": ["in", accounts]},
		fields=list(_ROW),
	):
		put_away = ("status", "status_reason") if row.status == RETIRED else ()
		new = {k: v for k, v in said.items() if k not in put_away and cstr(v) != cstr(row.get(k))}
		if not new:
			continue
		if "status" in new:
			new["status_changed_on"] = now_datetime()
		frappe.db.set_value(TEMPLATES, row.name, new)
		_ask_meta(row.name, {k: cstr(row.get(k)) for k in WATCHED})


def _ask_meta(name: str, before: dict) -> None:
	frappe.enqueue(
		"frappe_whatsapp.template_sync.settle", queue="short", enqueue_after_commit=True, name=name, before=before
	)


def _said(field: str, value: dict) -> dict:
	if field == STATUS_EVENT:
		event = cstr(value.get("event")).upper()
		status = EVENT_STATUS.get(event, event)
		reason = cstr(value.get("reason"))
		return {"status": status, "status_reason": "" if reason in ("", "NONE") else reason[:300]} if status else {}
	if field == QUALITY_EVENT:
		return {"quality_score": cstr(value.get("new_quality_score"))}
	return {"category": cstr(value.get("new_category"))} if value.get("new_category") else {}


def settle(name: str, before: dict) -> None:
	"""The template as Meta has it now, then the news to the apps when it differs from `before`. If Meta does not answer, what the event said stands until the daily read."""
	doc = frappe.get_doc(TEMPLATES, name)
	account = frappe.db.get_value("WhatsApp Account", doc.whatsapp_account, ["name", "url", "version"], as_dict=True)
	if account and doc.id and not transport.is_demo(account.name):
		try:
			now = transport.api(
				account.name, "GET", f"{account.url}/{account.version}/{doc.id}?fields=id,status,category,quality_score,rejected_reason",
				headers=_headers(account.name),
			)
		except Exception:
			now = {}
		if cstr((now or {}).get("id")) == cstr(doc.id):
			_judge(doc, now)
			frappe.db.set_value(TEMPLATES, name, {k: doc.get(k) for k in (*WATCHED, "status_reason", "status_changed_on")})
	after = {k: cstr(doc.get(k)) for k in WATCHED}
	if after != {k: cstr(before.get(k)) for k in WATCHED}:
		announce(name, before, after)


def announce(name: str, before: dict, after: dict) -> None:
	"""Tell every app of the hook: `fn(name, before, after)`, both with status, category and quality_score; `before` is empty for a template seen for the first time. One that fails never stops the others."""
	for path in frappe.get_hooks(HOOK) or []:
		try:
			frappe.get_attr(path)(name, before, after)
		except Exception:
			frappe.log_error(title=f"{HOOK}: {path} failed", message=frappe.get_traceback())


# Put away, and back.


def retire(name: str) -> str:
	"""Put a template away: it stays at Meta and in the messages that used it, and nobody can pick it. Answers the state it had."""
	status = cstr(frappe.db.get_value(TEMPLATES, name, "status", for_update=True))
	if status != RETIRED:
		frappe.db.set_value(TEMPLATES, name, {"status": RETIRED, "status_changed_on": now_datetime()})
	return status


def unretire(name: str, status: str) -> None:
	"""The state it had, then Meta's own."""
	if frappe.db.get_value(TEMPLATES, name, "status", for_update=True) != RETIRED:
		return
	frappe.db.set_value(TEMPLATES, name, {"status": status, "status_changed_on": now_datetime()})
	_ask_meta(name, {"status": RETIRED})
