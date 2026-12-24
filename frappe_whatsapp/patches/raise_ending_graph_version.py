"""A WhatsApp account on a Graph API version that Meta stopped answering, or stops within six months, moves to the current one."""

from datetime import date

import frappe

from frappe_whatsapp.graph_version import current_version


def execute():
	for account in frappe.get_all("WhatsApp Account", fields=["name", "version"]):
		version = current_version(account.version, date.today())
		if version != account.version:
			# Every sender reads the account's version when it sends: nothing queued keeps the old one.
			frappe.db.set_value("WhatsApp Account", account.name, "version", version, update_modified=False)
