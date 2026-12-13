"""Who may call each whitelisted WhatsApp method, which HTTP verbs it takes, and the webhook's guest edges."""

import json
from unittest.mock import Mock, patch

import frappe
import pymysql
import requests

from frappe_whatsapp import transport
from frappe_whatsapp import flow_builder
from frappe_whatsapp import webhook_receipts as receipts
from frappe_whatsapp.demo import (
    simulate_conversation,
    simulate_delivery_status,
    simulate_inbound_reaction,
    simulate_inbound_text,
)
from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_account.whatsapp_account import WhatsAppAccount
from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_flow import whatsapp_flow
from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_flow.whatsapp_flow import WhatsAppFlow
from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_message.whatsapp_message import (
    WhatsAppMessage,
    send_template,
)
from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_notification import whatsapp_notification
from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates import whatsapp_templates
from frappe_whatsapp.testing import IntegrationTestCase
from frappe_whatsapp.utils import bulk_messaging, webhook

ACCOUNT = "Test WA Security Account"
VERIFY_TOKEN = "fictional-verify-token-7f3a"
OUTSIDER = "wa-security-outsider@example.com"
MANAGER = "wa-security-manager@example.com"
BULK = "BULK-WA-SECURITY-0001"
NO_META = AssertionError("an unauthorized call must not reach Meta")

# Methods that change state at Meta or in the site: a cross-site GET must not run them.
POST_ONLY = (
    bulk_messaging.retry_failed,
    bulk_messaging.import_recipients,
    whatsapp_templates.fetch,
    whatsapp_notification.call_trigger_notifications,
    send_template,
    WhatsAppMessage.send_read_receipt,
    WhatsAppAccount.subscribe_app,
    WhatsAppFlow.create_on_whatsapp,
    WhatsAppFlow.upload_flow_json,
    WhatsAppFlow.publish_flow,
    WhatsAppFlow.deprecate_flow,
    WhatsAppFlow.delete_from_whatsapp,
    WhatsAppFlow.get_flow_preview,
    WhatsAppFlow.send_test,
    WhatsAppFlow.get_flow_status,
    WhatsAppFlow.sync_from_whatsapp,
    whatsapp_flow.import_flow_from_whatsapp,
    whatsapp_flow.sync_all_flows,
    simulate_inbound_text,
    simulate_inbound_reaction,
    simulate_delivery_status,
    simulate_conversation,
)


def _user(email, roles=()):
    if not frappe.db.exists("User", email):
        frappe.get_doc({"doctype": "User", "email": email, "first_name": email.split("@")[0],
                        "send_welcome_email": 0}).insert(ignore_permissions=True)
    user = frappe.get_doc("User", email)
    if roles:
        user.add_roles(*roles)
    return email


def _account():
    if not frappe.db.exists("WhatsApp Account", ACCOUNT):
        frappe.get_doc({
            "doctype": "WhatsApp Account", "account_name": ACCOUNT, "status": "Active",
            "url": "https://graph.facebook.com", "version": "v17.0", "phone_id": "9941109",
            "business_id": "security_business_id", "app_id": "security_app_id",
            "display_phone_number": "15555550199", "webhook_verify_token": VERIFY_TOKEN,
        }).insert(ignore_permissions=True)
        from frappe.utils.password import set_encrypted_password
        set_encrypted_password("WhatsApp Account", ACCOUNT, "fictional-security-token", "token")


class SecurityCase(IntegrationTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        frappe.set_user("Administrator")
        if not frappe.db.exists("Role", "WhatsApp Manager"):
            frappe.get_doc({"doctype": "Role", "role_name": "WhatsApp Manager", "desk_access": 1}).insert()
        _user(OUTSIDER)
        _user(MANAGER, ("WhatsApp Manager",))
        _account()
        frappe.db.commit()  # nosemgrep: frappe-manual-commit -- users and account must survive each test's rollback

    def setUp(self):
        frappe.set_user("Administrator")
        self.addCleanup(frappe.set_user, "Administrator")

    def as_user(self, user):
        frappe.set_user(user)

    def _bulk(self, status="Queued", sent=2, recipients=2):
        frappe.db.delete("Bulk WhatsApp Message", {"name": BULK})
        frappe.db.delete("WhatsApp Message", {"bulk_message_reference": BULK})
        doc = frappe.get_doc({
            "doctype": "Bulk WhatsApp Message", "title": "Test WA Security Bulk",
            "recipient_type": "Individual", "status": status, "recipient_count": recipients,
            "sent_count": sent, "whatsapp_account": ACCOUNT,
        })
        doc.name = BULK
        doc.docstatus = 1
        doc.db_insert()
        return doc

    def _message(self, status="Failed", bulk=None):
        doc = frappe.get_doc({
            "doctype": "WhatsApp Message", "type": "Incoming", "from": "15555550123",
            "message": "fictional", "content_type": "text", "status": status,
            "message_id": "wamid.security_" + frappe.generate_hash(length=8),
            "whatsapp_account": ACCOUNT, "bulk_message_reference": bulk,
        })
        doc.flags.ignore_validate = True
        doc.db_insert()
        return frappe.get_doc("WhatsApp Message", doc.name)


class TestWhitelistedPermissions(SecurityCase):
    def test_state_changing_methods_take_post_only(self):
        for fn in POST_ONLY:
            with self.subTest(fn.__qualname__):
                self.assertEqual(list(frappe.allowed_http_methods_for_whitelisted_func[fn]), ["POST"])

    def test_bulk_progress_needs_read_on_the_bulk_message(self):
        self._bulk()
        self.as_user(OUTSIDER)
        with self.assertRaises(frappe.PermissionError):
            bulk_messaging.get_progress(BULK)

    def test_bulk_retry_needs_write_on_the_bulk_message(self):
        self._bulk()
        self._message(bulk=BULK)
        self.as_user(OUTSIDER)
        with patch("frappe.enqueue_doc") as enqueue, self.assertRaises(frappe.PermissionError):
            bulk_messaging.retry_failed(BULK)
        enqueue.assert_not_called()

    def test_recipient_import_reads_only_doctypes_the_user_may_read(self):
        recipients = frappe.get_doc({"doctype": "WhatsApp Recipient List", "list_name": "Test WA Security List"})
        recipients.append("recipients", {"mobile_number": "15555550100"})
        recipients.insert(ignore_permissions=True)
        self.as_user(MANAGER)
        with self.assertRaises(frappe.PermissionError):
            bulk_messaging.import_recipients(
                list_name=recipients.name, doctype="WhatsApp Account", mobile_field="display_phone_number",
                data_fields=json.dumps(["webhook_verify_token"]),
            )
        frappe.set_user("Administrator")
        stored = frappe.get_all("WhatsApp Recipient", filters={"parent": recipients.name},
                                fields=["mobile_number", "recipient_data"])
        self.assertEqual([row.mobile_number for row in stored], ["15555550100"])
        self.assertNotIn(VERIFY_TOKEN, json.dumps(stored))

    def test_recipient_import_needs_write_on_the_list(self):
        recipients = frappe.get_doc({"doctype": "WhatsApp Recipient List", "list_name": "Test WA Security List 2"})
        recipients.append("recipients", {"mobile_number": "15555550100"})
        recipients.insert(ignore_permissions=True)
        self.as_user(OUTSIDER)
        with self.assertRaises(frappe.PermissionError):
            bulk_messaging.import_recipients(list_name=recipients.name, doctype="User", mobile_field="mobile_no")

    def test_recipient_import_refuses_a_negative_or_oversized_limit(self):
        recipients = frappe.get_doc({"doctype": "WhatsApp Recipient List", "list_name": "Test WA Security List 3"})
        recipients.append("recipients", {"mobile_number": "15555550100"})
        recipients.insert(ignore_permissions=True)
        for limit in (-1, "-5", bulk_messaging.MAX_IMPORT_RECIPIENTS + 1, "2.5", "many", "²"):
            with self.subTest(limit=limit), self.assertRaises(frappe.ValidationError):
                bulk_messaging.import_recipients(list_name=recipients.name, doctype="User",
                                                 mobile_field="mobile_no", limit=limit)

    def test_recipient_import_without_a_limit_reads_at_most_the_cap(self):
        recipients = frappe.get_doc({"doctype": "WhatsApp Recipient List", "list_name": "Test WA Security List 4"})
        recipients.append("recipients", {"mobile_number": "15555550100"})
        recipients.insert(ignore_permissions=True)
        for limit in (0, "00", "000"):
            with self.subTest(limit=limit), \
                    patch("frappe.get_list", return_value=[frappe._dict(mobile_no="15555550101")]) as get_list:
                bulk_messaging.import_recipients(list_name=recipients.name, doctype="User", mobile_field="mobile_no",
                                                 limit=limit)
                self.assertEqual(get_list.call_args.kwargs["limit"], bulk_messaging.MAX_IMPORT_RECIPIENTS)

    def test_template_sync_needs_write_on_templates(self):
        self.as_user(OUTSIDER)
        with patch("frappe_whatsapp.transport.api", side_effect=NO_META) as api, \
                self.assertRaises(frappe.PermissionError):
            whatsapp_templates.fetch()
        api.assert_not_called()

    def test_notification_trigger_needs_write_on_notifications(self):
        self.as_user(OUTSIDER)
        with patch.object(whatsapp_notification, "trigger_notifications") as trigger, \
                self.assertRaises(frappe.PermissionError):
            whatsapp_notification.call_trigger_notifications()
        trigger.assert_not_called()

    def test_flow_listing_and_import_need_flow_permission(self):
        self.as_user(OUTSIDER)
        calls = (
            lambda: whatsapp_flow.get_whatsapp_flows(ACCOUNT),
            lambda: whatsapp_flow.import_flow_from_whatsapp(ACCOUNT, "4410098"),
            lambda: whatsapp_flow.sync_all_flows(ACCOUNT),
        )
        with patch("frappe_whatsapp.transport.raw", side_effect=NO_META) as raw:
            for call in calls:
                with self.subTest(call), self.assertRaises(frappe.PermissionError):
                    call()
        raw.assert_not_called()

    def test_subscribe_app_needs_write_on_the_account(self):
        account = frappe.get_doc("WhatsApp Account", ACCOUNT)
        self.as_user(OUTSIDER)
        with patch("frappe_whatsapp.transport.api", side_effect=NO_META) as api, \
                self.assertRaises(frappe.PermissionError):
            account.subscribe_app()
        api.assert_not_called()

    def test_read_receipt_needs_write_on_the_message(self):
        message = self._message(status="received")
        self.as_user(OUTSIDER)
        with patch("frappe_whatsapp.transport.api", side_effect=NO_META) as api, \
                self.assertRaises(frappe.PermissionError):
            message.send_read_receipt()
        api.assert_not_called()

    def test_read_receipt_logs_a_failure_that_left_no_provider_response(self):
        message = self._message(status="received")
        frappe.flags.integration_request = None
        logs = frappe.db.count("Error Log", {"method": "WhatsApp API Error"})
        with patch("frappe_whatsapp.transport.api", side_effect=requests.ConnectionError("fictional")):
            self.assertIsNone(message.send_read_receipt())
        self.assertEqual(frappe.db.count("Error Log", {"method": "WhatsApp API Error"}), logs + 1)
        self.assertNotIn("fictional-security-token", frappe.get_last_doc("Error Log").error or "")


def _meta_reply(status, body):
    reply = requests.Response()
    reply.status_code = status
    reply._content = body
    return reply


class TestProviderError(SecurityCase):
    def test_reads_the_error_of_a_refused_reply(self):
        frappe.flags.integration_request = _meta_reply(400, b'{"error": {"message": "fictional refusal"}}')
        self.addCleanup(setattr, frappe.flags, "integration_request", None)
        self.assertEqual(transport.provider_error(), {"message": "fictional refusal"})

    def test_is_empty_without_a_readable_reply(self):
        self.addCleanup(setattr, frappe.flags, "integration_request", None)
        for reply in (None, _meta_reply(502, b"<html>bad gateway</html>"), _meta_reply(200, b"[1]")):
            with self.subTest(reply):
                frappe.flags.integration_request = reply
                self.assertEqual(transport.provider_error(), {})

    def test_subscribe_app_shows_metas_reason_for_a_refusal(self):
        def refuse(*args, **kwargs):
            frappe.flags.integration_request = _meta_reply(400, b'{"error": {"message": "fictional refusal"}}')
            raise requests.HTTPError("400 Client Error")

        self.addCleanup(setattr, frappe.flags, "integration_request", None)
        account = frappe.get_doc("WhatsApp Account", ACCOUNT)
        with patch("frappe_whatsapp.transport.api", side_effect=refuse), \
                self.assertRaisesRegex(frappe.ValidationError, "fictional refusal"):
            account.subscribe_app()


class TestWebhookVerification(SecurityCase):
    def verify(self, **params):
        frappe.local.form_dict = frappe._dict(params)
        request = frappe._dict(method="GET")
        with patch("frappe_whatsapp.utils.webhook.frappe.request", request):
            return webhook.webhook()

    def test_challenge_is_echoed_as_plain_text_for_the_right_token(self):
        response = self.verify(**{"hub.challenge": "<script>alert(1)</script>", "hub.verify_token": VERIFY_TOKEN})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "text/plain")
        self.assertEqual(response.get_data(as_text=True), "<script>alert(1)</script>")

    def test_missing_empty_or_case_changed_tokens_are_refused(self):
        frappe.db.set_value("WhatsApp Account", ACCOUNT, "webhook_verify_token", "")
        try:
            for params in ({}, {"hub.verify_token": ""}, {"hub.verify_token": VERIFY_TOKEN.upper()}):
                with self.subTest(params), self.assertRaises(frappe.ValidationError):
                    self.verify(**{"hub.challenge": "fictional-challenge", **params})
        finally:
            frappe.db.set_value("WhatsApp Account", ACCOUNT, "webhook_verify_token", VERIFY_TOKEN)


class TestConcurrentWebhookDelivery(SecurityCase):
    """Meta delivering one event twice at once, on MariaDB's snapshot isolation."""

    def setUp(self):
        super().setUp()
        self.commit_functions = list(frappe.db.after_commit._functions)
        self.event = {"provider": "WhatsApp", "account_id": "fictional-phone", "app_id": "fictional-app",
                      "event_type": "status", "event_id": "concurrent-" + frappe.generate_hash(length=12),
                      "payload": {"fictional": True}}
        self.key = receipts._prepare(self.event)["event_key"]
        conf = frappe.conf
        self.other = pymysql.connect(host=conf.db_host or "127.0.0.1", port=int(conf.db_port or 3306),
                                     user=conf.db_user or conf.db_name, password=conf.db_password,
                                     database=conf.db_name, autocommit=False)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        frappe.db.rollback()  # release this transaction's lock on the receipt row before the other session deletes it
        with self.other.cursor() as cursor:
            cursor.execute(f"DELETE FROM `tab{receipts.DOCTYPE}` WHERE name=%s", (self.key,))
        self.other.commit()
        self.other.close()
        frappe.db.after_commit._functions.clear()
        frappe.db.after_commit._functions.extend(self.commit_functions)

    def _commit_elsewhere(self):
        values = receipts._prepare(self.event)
        values.pop("doctype")
        values.update(name=self.key, owner="Guest", modified_by="Guest", docstatus=0, idx=0,
                      creation=values["received_at"], modified=values["received_at"])
        columns = ", ".join(f"`{column}`" for column in values)
        with self.other.cursor() as cursor:
            cursor.execute(f"INSERT INTO `tab{receipts.DOCTYPE}` ({columns}) VALUES ({', '.join(['%s'] * len(values))})",
                           list(values.values()))
        self.other.commit()

    def test_a_duplicate_committed_after_this_snapshot_is_recorded_once(self):
        frappe.db.sql(f"SELECT COUNT(*) FROM `tab{receipts.DOCTYPE}`")
        self._commit_elsewhere()
        with patch.object(webhook.signature, "verify_request", return_value=[object()]), \
                patch.object(webhook, "receipt_events", return_value=[self.event]), \
                patch.object(receipts, "record_events", wraps=receipts.record_events) as record, \
                patch("frappe.enqueue"):
            self.assertEqual(webhook.post(), [self.key])
        self.assertEqual(record.call_count, 2, "the first attempt must lose the race on its old snapshot")
        self.assertEqual(frappe.db.count(receipts.DOCTYPE, {"event_key": self.key}), 1)

    def test_one_event_twice_in_one_batch_is_recorded_once(self):
        with patch("frappe.enqueue"):
            names = receipts.record_events([self.event, dict(self.event)])
        self.assertEqual(names, [self.key, self.key])
        self.assertEqual(frappe.db.count(receipts.DOCTYPE, {"event_key": self.key}), 1)


class TestFlowActions(SecurityCase):
    """Every WhatsApp Flow action needs write on the flow; a caller that authorized the user itself sets the flag."""

    def setUp(self):
        super().setUp()
        spec = {"flow_name": "Test WA Security Flow", "screens": [
            {"title": "Datos", "fields": [{"name": "first_name", "type": "TextInput", "label": "Nombre"}]}]}
        self.flow = flow_builder.sync_flow(spec, whatsapp_account=ACCOUNT)["flow"]
        frappe.db.set_value("WhatsApp Flow", self.flow, "flow_id", "4410077")

    def test_each_action_needs_write_on_the_flow(self):
        flow = frappe.get_doc("WhatsApp Flow", self.flow)
        actions = (
            flow.create_on_whatsapp, flow.upload_flow_json, flow.publish_flow, flow.deprecate_flow,
            flow.delete_from_whatsapp, flow.get_flow_preview, lambda: flow.send_test("15555550123"),
            flow.get_flow_status, flow.sync_from_whatsapp,
        )
        self.as_user(OUTSIDER)
        with patch("frappe_whatsapp.transport.raw", side_effect=NO_META) as raw, \
                patch("frappe_whatsapp.transport.api", side_effect=NO_META) as api:
            for action in actions:
                with self.subTest(action), self.assertRaises(frappe.PermissionError):
                    action()
        raw.assert_not_called()
        api.assert_not_called()
        self.assertFalse(frappe.db.exists("WhatsApp Message", {"flow": self.flow}))

    def test_a_caller_that_authorized_the_user_publishes_through_the_flag(self):
        flow = frappe.get_doc("WhatsApp Flow", self.flow)
        flow.flags.ignore_permissions = True
        self.as_user(OUTSIDER)
        with patch("frappe_whatsapp.transport.raw", return_value=Mock(status_code=200)) as raw:
            flow.publish_flow()
        self.assertTrue(raw.call_args.args[2].endswith("/4410077/publish"))
        self.assertEqual(frappe.db.get_value("WhatsApp Flow", self.flow, "status"), "Published")


class TestBulkCompletion(SecurityCase):
    """Bulk workers count each recipient once and the last one closes the bulk, on MariaDB's snapshot isolation."""

    def setUp(self):
        super().setUp()
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        frappe.db.rollback()
        frappe.db.delete("Bulk WhatsApp Message", {"name": BULK})
        frappe.db.delete("WhatsApp Message", {"bulk_message_reference": BULK})
        frappe.db.commit()  # nosemgrep: frappe-manual-commit -- the worker under test commits its count

    def _loaded_bulk(self, sent):
        self._bulk(sent=sent)
        return frappe.get_doc("Bulk WhatsApp Message", BULK)

    def test_the_last_recipient_closes_a_clean_bulk_completed(self):
        doc = self._loaded_bulk(sent=1)
        doc._count_processed(failed=False)
        self.assertEqual(frappe.db.get_value("Bulk WhatsApp Message", BULK, ["sent_count", "status"]),
                         (2, "Completed"))

    def test_a_failed_send_marks_the_bulk_partially_failed_for_good(self):
        doc = self._loaded_bulk(sent=0)
        doc._count_processed(failed=True)
        self.assertEqual(frappe.db.get_value("Bulk WhatsApp Message", BULK, "status"), "Partially Failed")
        frappe.get_doc("Bulk WhatsApp Message", BULK)._count_processed(failed=False)
        self.assertEqual(frappe.db.get_value("Bulk WhatsApp Message", BULK, ["sent_count", "status"]),
                         (2, "Partially Failed"))

    def test_a_message_meta_refused_marks_the_finished_bulk_partially_failed(self):
        doc = self._loaded_bulk(sent=1)
        self._message(status="Failed", bulk=BULK)
        doc._count_processed(failed=False)
        self.assertEqual(frappe.db.get_value("Bulk WhatsApp Message", BULK, "status"), "Partially Failed")

    def test_an_unfinished_bulk_stays_queued(self):
        doc = self._loaded_bulk(sent=0)
        doc._count_processed(failed=False)
        self.assertEqual(frappe.db.get_value("Bulk WhatsApp Message", BULK, ["sent_count", "status"]),
                         (1, "Queued"))

    def test_a_count_another_worker_committed_after_this_snapshot_is_kept(self):
        self._bulk(sent=0)
        frappe.db.commit()  # nosemgrep: frappe-manual-commit -- the other session must see the bulk
        doc = frappe.get_doc("Bulk WhatsApp Message", BULK)
        conf = frappe.conf
        other = pymysql.connect(host=conf.db_host or "127.0.0.1", port=int(conf.db_port or 3306),
                                user=conf.db_user or conf.db_name, password=conf.db_password,
                                database=conf.db_name, autocommit=False)
        try:
            with other.cursor() as cursor:
                cursor.execute("UPDATE `tabBulk WhatsApp Message` SET sent_count = sent_count + 1 WHERE name=%s",
                               (BULK,))
            other.commit()
        finally:
            other.close()
        doc._count_processed(failed=False)
        self.assertEqual(frappe.db.get_value("Bulk WhatsApp Message", BULK, ["sent_count", "status"]),
                         (2, "Completed"))
