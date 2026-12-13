"""WhatsApp Flow action permissions, the recipient import cap and the bulk completion count."""

import unittest
from unittest.mock import Mock, call, patch

import frappe

from frappe_whatsapp import transport
from frappe_whatsapp.frappe_whatsapp.doctype.bulk_whatsapp_message.bulk_whatsapp_message import BulkWhatsAppMessage
from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_flow.whatsapp_flow import WhatsAppFlow
from frappe_whatsapp.utils import bulk_messaging

NO_META = AssertionError("a refused flow action must not reach Meta")


class TestImportLimit(unittest.TestCase):
    def test_an_empty_limit_reads_at_most_the_cap(self):
        for limit in (None, "", 0, "0", "00", "000"):
            with self.subTest(limit=limit):
                self.assertEqual(bulk_messaging._import_limit(limit), bulk_messaging.MAX_IMPORT_RECIPIENTS)

    def test_a_limit_inside_the_cap_is_kept(self):
        self.assertEqual(bulk_messaging._import_limit(25), 25)
        self.assertEqual(bulk_messaging._import_limit(" 25 "), 25)
        self.assertEqual(bulk_messaging._import_limit(bulk_messaging.MAX_IMPORT_RECIPIENTS),
                         bulk_messaging.MAX_IMPORT_RECIPIENTS)

    def test_a_negative_fractional_or_oversized_limit_is_refused(self):
        for limit in (-1, "-5", "2.5", "many", "²", True, False, bulk_messaging.MAX_IMPORT_RECIPIENTS + 1):
            with self.subTest(limit=limit), self.assertRaises(frappe.ValidationError):
                bulk_messaging._import_limit(limit)

    def test_the_import_refuses_a_bad_limit_before_loading_the_list(self):
        with patch.object(frappe, "get_doc") as get_doc, self.assertRaises(frappe.ValidationError):
            bulk_messaging.import_recipients("list", "User", "mobile_no", limit=-3)
        get_doc.assert_not_called()


class TestFlowActionPermission(unittest.TestCase):
    def setUp(self):
        self.flow = WhatsAppFlow({"name": "fictional-flow", "whatsapp_account": "fictional-account",
                                  "flow_id": "4410098", "status": "Draft"})
        self.flow.check_permission = Mock()
        self.account = frappe._dict(check_permission=Mock())
        self.get_doc = self.enterContext(patch.object(frappe, "get_doc", return_value=self.account))

    def test_the_gate_needs_write_on_the_flow_and_read_on_its_account(self):
        self.assertIs(self.flow._account_for_change(), self.account)
        self.flow.check_permission.assert_called_once_with("write")
        self.get_doc.assert_called_once_with("WhatsApp Account", "fictional-account")
        self.account.check_permission.assert_called_once_with("read")

    def test_a_refused_flow_never_loads_the_account(self):
        self.flow.check_permission.side_effect = frappe.PermissionError("no write")
        with self.assertRaises(frappe.PermissionError):
            self.flow._account_for_change()
        self.get_doc.assert_not_called()

    def test_a_caller_that_authorized_the_user_skips_the_account_read(self):
        self.flow.flags.ignore_permissions = True
        self.flow._account_for_change()
        self.flow.check_permission.assert_called_once_with("write")
        self.account.check_permission.assert_not_called()

    def test_every_action_is_gated_before_meta(self):
        actions = (
            "create_on_whatsapp", "upload_flow_json", "publish_flow", "deprecate_flow", "delete_from_whatsapp",
            "get_flow_preview", "get_flow_status", "sync_from_whatsapp",
        )
        refused = frappe.PermissionError("no write")
        with patch.object(WhatsAppFlow, "_account_for_change", side_effect=refused) as gate, \
                patch.object(transport, "raw", side_effect=NO_META), \
                patch.object(transport, "api", side_effect=NO_META), \
                patch.object(frappe, "new_doc", side_effect=NO_META):
            for name in actions:
                with self.subTest(name), self.assertRaises(frappe.PermissionError):
                    getattr(self.flow, name)()
            with self.assertRaises(frappe.PermissionError):
                self.flow.send_test("15555550123")
        self.assertEqual(gate.call_count, len(actions) + 1)


class TestBulkCompletionCount(unittest.TestCase):
    def setUp(self):
        self.bulk = BulkWhatsAppMessage({"doctype": "Bulk WhatsApp Message", "name": "BULK-WA-FICTIONAL"})
        self.db = Mock()
        for name in ("commit", "sql", "get_value", "count", "set_value"):
            self.enterContext(patch.object(frappe.db, name, getattr(self.db, name)))

    def test_the_count_starts_a_fresh_transaction_with_one_atomic_update(self):
        self.db.get_value.return_value = (1, 3, "Queued")
        self.bulk._count_processed(failed=False)
        self.assertEqual(self.db.mock_calls[0], call.commit())
        sql, values = self.db.sql.call_args.args
        self.assertIn("sent_count = sent_count + 1", sql)
        self.assertEqual(values, {"failed": 0, "name": "BULK-WA-FICTIONAL"})
        self.assertEqual(self.db.mock_calls[1][0], "sql")
        self.db.set_value.assert_not_called()

    def test_the_worker_that_reaches_the_total_closes_a_clean_bulk(self):
        self.db.get_value.return_value = (3, 3, "Queued")
        self.db.count.return_value = 0
        self.bulk._count_processed(failed=False)
        self.db.set_value.assert_called_once_with("Bulk WhatsApp Message", "BULK-WA-FICTIONAL", "status",
                                                  "Completed", update_modified=False)

    def test_an_earlier_failed_send_keeps_the_finished_bulk_partially_failed(self):
        self.db.get_value.return_value = (3, 3, "Partially Failed")
        self.db.count.return_value = 0
        self.bulk._count_processed(failed=False)
        self.assertEqual(self.db.set_value.call_args.args[3], "Partially Failed")

    def test_a_failed_message_marks_the_finished_bulk_partially_failed(self):
        self.db.get_value.return_value = (3, 3, "Queued")
        self.db.count.return_value = 1
        self.bulk._count_processed(failed=True)
        self.assertEqual(self.db.sql.call_args.args[1]["failed"], 1)
        self.assertEqual(self.db.set_value.call_args.args[3], "Partially Failed")


if __name__ == "__main__":
    unittest.main()
