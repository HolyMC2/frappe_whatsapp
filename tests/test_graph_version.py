"""The Graph API version of a WhatsApp account: none ends unnoticed, and a saved one only moves up."""

import json
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import frappe

from frappe_whatsapp import graph_version
from frappe_whatsapp.patches import raise_ending_graph_version

APP = Path(graph_version.__file__).parent
NOTICE = 90  # days to move before Meta stops answering


class TestGraphVersion(unittest.TestCase):
	def test_the_version_new_accounts_speak_has_time_left(self):
		ends = graph_version.VERSION_ENDS[graph_version.DEFAULT_VERSION]
		self.assertGreater(ends, date.today() + timedelta(days=NOTICE), f"move DEFAULT_VERSION; dates in {graph_version.__file__}")

	def test_a_new_account_starts_on_it(self):
		doctype = json.loads((APP / "frappe_whatsapp/doctype/whatsapp_account/whatsapp_account.json").read_text())
		field = next(f for f in doctype["fields"] if f["fieldname"] == "version")
		self.assertEqual(field.get("default"), graph_version.DEFAULT_VERSION)

	def test_a_saved_version_only_moves_up(self):
		today = date(2026, 12, 24)
		for saved, kept in (
			("v21.0", "v25.0"),  # ends in four weeks
			("v22.0", "v25.0"),  # ends within six months
			("v17.0", "v25.0"),  # ended before the table begins
			("", "v25.0"),
			(None, "v25.0"),
			("v23.0", "v23.0"),
			("v25.0", "v25.0"),
			("v27.0", "v27.0"),
			("algo", "algo"),  # not a version: a person has to look at it
		):
			with self.subTest(saved):
				self.assertEqual(graph_version.current_version(saved, today), kept)

	def test_the_patch_moves_each_ending_account_and_no_other(self):
		rows = [frappe._dict(name=n, version=v) for n, v in (("A", "v21.0"), ("B", "v25.0"), ("C", "v27.0"), ("D", None))]
		with (
			patch.object(frappe, "get_all", return_value=rows),
			patch.object(frappe.db, "set_value") as write,
			patch.object(raise_ending_graph_version, "date", Mock(today=lambda: date(2026, 12, 24))),
		):
			raise_ending_graph_version.execute()
		self.assertEqual([call.args for call in write.call_args_list],
			[("WhatsApp Account", name, "version", "v25.0") for name in ("A", "D")])
