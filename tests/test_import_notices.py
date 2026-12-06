"""A muted Data Import sends no WhatsApp notices; everything else still does.

frappe_whatsapp's `*` doc events schedule a WhatsApp Notification per write. A
Data Import with «Don't Send Emails» (doco's generic import always sets it)
must not send one template message per imported row.
"""

import types
import unittest
from unittest.mock import patch

import frappe

from frappe_whatsapp import utils

DOC = types.SimpleNamespace(doctype="Contact", name="CONT-0001")


class TestImportNotices(unittest.TestCase):
    def _scheduled(self, **flags):
        with (
            patch.object(utils, "EVENT_MAP", {"after_insert": "After Insert"}),
            patch.object(utils, "get_notifications_map", return_value={"Contact": {"After Insert": ["Bienvenida"]}}),
            patch.object(utils, "_schedule_whatsapp_notification") as schedule,
            patch.dict(frappe.flags, flags),
        ):
            utils.run_server_script_for_doc_event(DOC, "after_insert")
        return schedule.call_count

    def test_a_write_outside_an_import_schedules_its_notice(self):
        self.assertEqual(self._scheduled(), 1)

    def test_a_muted_import_schedules_nothing(self):
        self.assertEqual(self._scheduled(in_import=True, mute_emails=True), 0)

    def test_an_import_that_sends_emails_keeps_its_notices(self):
        self.assertEqual(self._scheduled(in_import=True, mute_emails=False), 1)


if __name__ == "__main__":
    unittest.main()
