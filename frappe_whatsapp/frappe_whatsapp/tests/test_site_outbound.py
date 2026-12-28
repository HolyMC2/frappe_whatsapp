"""The template-variable contract (frappe_whatsapp.template_vars): one answer to «what fills {{n}}» for the Cloud API send and the manual wa.me prefill."""

# Copyright (c) 2022, Shridhar Patil and Contributors
# See license.txt

import json
from unittest.mock import patch

import frappe
from frappe_whatsapp import transport
from frappe_whatsapp.legacy_outbox import LegacySendBlocked
from frappe_whatsapp.testing import IntegrationTestCase, make_default_account
from frappe_whatsapp.frappe_whatsapp.tests.fakes import Response

# Fictional, but numeric like a real Graph phone-number id: the send fence only
# scopes /{digits}/messages. Every request is answered by the double in setUp.
PHONE_ID = "9941101"
MESSAGES_URL = f"https://graph.facebook.com/v17.0/{PHONE_ID}/messages"
# Copyright (c) 2025, Shridhar Patil and Contributors
# See license.txt


# Fictional, but numeric like a real Graph phone-number id: the send fence only
# scopes /{digits}/messages. Every request is answered by the double in setUp.
PHONE_ID__bulk_whatsapp_message = "9941103"
MESSAGES_URL__bulk_whatsapp_message = f"https://graph.facebook.com/v17.0/{PHONE_ID__bulk_whatsapp_message}/messages"

from frappe_whatsapp.utils.bulk_messaging import (
    get_progress,
    import_recipients,
    retry_failed,
)

from contextlib import contextmanager
from datetime import date
from frappe_whatsapp import template_vars as tv

PREFIX = "zz_tv_"
from unittest.mock import MagicMock

import pathlib
import re
import unittest

_ACCOUNT = "TRANSPORT-TEST-ACC"
_GRAPH = "https://graph.facebook.com"

import copy
import hashlib
from datetime import timedelta
from frappe.utils import now_datetime

from frappe_whatsapp import delivery
from frappe_whatsapp.webhook_receipts import ReceiptError, canonical, digest
import sys
from unittest.mock import Mock

from frappe_whatsapp import legacy_outbox as adapter

# Fictional, but numeric like a real Graph phone-number id: the send fence only
# scopes /{digits}/messages. Every request is answered by the double in setUp.
PHONE_ID__whatsapp_notification = "9941102"
MESSAGES_URL__whatsapp_notification = f"https://graph.facebook.com/v17.0/{PHONE_ID__whatsapp_notification}/messages"
# Copyright (c) 2022, Shridhar Patil and Contributors
# See license.txt

from frappe.utils import add_to_date
# Copyright (c) 2025, Shridhar Patil and Contributors
# See license.txt


from frappe_whatsapp.utils import (
    format_number,
    get_notifications_map,
    get_whatsapp_account,
    run_server_script_for_doc_event,
    trigger_whatsapp_notifications,
)
# Copyright (c) 2025, Shridhar Patil and Contributors
# See license.txt


from frappe_whatsapp.frappe_whatsapp.report.bulk_whatsapp_status.bulk_whatsapp_status import (
    execute,
    get_columns,
    get_data,
)




class TestWhatsAppMessage(IntegrationTestCase):
    """Tests for WhatsApp Message doctype."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._ensure_test_account()

    @classmethod
    def _ensure_test_account(cls):
        """Create a test WhatsApp Account if it doesn't exist."""
        if not frappe.db.exists("WhatsApp Account", "Test WA Msg Account"):
            account = frappe.get_doc({
                "doctype": "WhatsApp Account",
                "token": "test-token",
                "account_name": "Test WA Msg Account",
                "status": "Active",
                "url": "https://graph.facebook.com",
                "version": "v17.0",
                "phone_id": PHONE_ID,
                "business_id": "msg_test_business_id",
                "app_id": "msg_test_app_id",
                "webhook_verify_token": "msg_test_verify_token",
                "is_default_incoming": 1,
                "is_default_outgoing": 1,
            })
            account.insert(ignore_permissions=True)
            frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

    def setUp(self):
        # Set password within each test's transaction scope
        from frappe.utils.password import set_encrypted_password
        set_encrypted_password("WhatsApp Account", "Test WA Msg Account", "test_token_123", "token")
        make_default_account("Test WA Msg Account")
        # Message sends leave through the fence's own requests.request
        # (transport._message_api), not make_post_request. Double that physical
        # boundary for every test so nothing can reach Meta.
        self.wamid = "wamid.test_unused"
        self.http = self.enterContext(patch.object(transport.requests, "request", side_effect=self._graph))
        self.old_post = self.enterContext(patch.object(transport, "make_post_request"))

    def _graph(self, method, url, **kwargs):
        """Graph accepting the send for the exact recipient it was given."""
        to = json.loads(kwargs["data"])["to"]
        return Response(payload={"messaging_product": "whatsapp", "contacts": [{"input": to, "wa_id": to}],
                                 "messages": [{"id": self.wamid}]})

    def _sent(self):
        """Body of the single message POST that reached the physical boundary."""
        self.http.assert_called_once()
        self.old_post.assert_not_called()
        args, kwargs = self.http.call_args
        self.assertEqual(args, ("POST", MESSAGES_URL))
        return json.loads(kwargs["data"])

    def tearDown(self):
        for name in frappe.get_all("WhatsApp Message", filters={"to": ["like", "9199%"]}, pluck="name"):
            frappe.delete_doc("WhatsApp Message", name, force=True)
        for name in frappe.get_all("WhatsApp Message", filters={"from": ["like", "9199%"]}, pluck="name"):
            frappe.delete_doc("WhatsApp Message", name, force=True)
        for name in frappe.get_all("WhatsApp Profiles", filters={"number": ["like", "9199%"]}, pluck="name"):
            frappe.delete_doc("WhatsApp Profiles", name, force=True)
        frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

    def test_incoming_message_creation(self):
        """Test creating an incoming WhatsApp message."""
        doc = frappe.get_doc({
            "doctype": "WhatsApp Message",
            "type": "Incoming",
            "from": "919900112233",
            "message": "Hello World",
            "message_id": "wamid.test_incoming_1",
            "content_type": "text",
            "whatsapp_account": "Test WA Msg Account",
        })
        doc.insert(ignore_permissions=True)
        self.assertTrue(frappe.db.exists("WhatsApp Message", doc.name))
        self.assertEqual(doc.type, "Incoming")

    def test_onload_carries_the_account_read_receipt_switch(self):
        """The form reads the switch from __onload, never from WhatsApp Account."""
        doc = frappe.get_doc({
            "doctype": "WhatsApp Message",
            "type": "Incoming",
            "from": "919900112233",
            "message": "Hola",
            "message_id": "wamid.test_onload_receipt",
            "content_type": "text",
            "whatsapp_account": "Test WA Msg Account",
        })
        doc.insert(ignore_permissions=True)
        for switch in (1, 0):
            frappe.db.set_value("WhatsApp Account", "Test WA Msg Account", "allow_auto_read_receipt", switch)
            loaded = frappe.get_doc("WhatsApp Message", doc.name)
            loaded.run_method("onload")
            self.assertEqual(loaded.get_onload().get("auto_read_receipt"), switch)

    def test_set_whatsapp_account_default(self):
        """Test that whatsapp_account is auto-set to default when not provided."""
        doc = frappe.get_doc({
            "doctype": "WhatsApp Message",
            "type": "Incoming",
            "from": "919900112244",
            "message": "Test default account",
            "message_id": "wamid.test_default_1",
            "content_type": "text",
        })
        doc.insert(ignore_permissions=True)
        self.assertEqual(doc.whatsapp_account, "Test WA Msg Account")

    def test_outgoing_text_message(self):
        """Test sending an outgoing text message."""
        self.wamid = "wamid.test_outgoing_1"
        doc = frappe.get_doc({
            "doctype": "WhatsApp Message",
            "type": "Outgoing",
            "to": "919900112255",
            "message": "Hello from test",
            "message_type": "Manual",
            "content_type": "text",
            "whatsapp_account": "Test WA Msg Account",
        })
        doc.insert(ignore_permissions=True)

        self.assertEqual(doc.message_id, "wamid.test_outgoing_1")
        self.assertEqual(doc.status, "Success")

        # Verify the request sent to Meta carried the correct data
        sent_data = self._sent()
        self.assertEqual(sent_data["messaging_product"], "whatsapp")
        self.assertEqual(sent_data["to"], "919900112255")
        self.assertEqual(sent_data["type"], "text")
        self.assertEqual(sent_data["text"]["body"], "Hello from test")

    def test_a_text_whose_links_are_all_signed_in_pages_goes_without_preview(self):
        """WhatsApp builds a link's preview as a logged-out visitor: a Desk link read «Login»."""
        from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_message.whatsapp_message import wants_link_preview

        site = frappe.utils.get_url()
        self.assertTrue(wants_link_preview("Tu equipo está listo"))
        self.assertFalse(wants_link_preview(f"Revisa {site}/crm/gastos/factura/ACC-PINV-0001"))
        self.assertFalse(wants_link_preview(f"«{site}/app/purchase-invoice/X»."))
        self.assertTrue(wants_link_preview(f"Mira {site}/productos/pantalla"))
        self.assertTrue(wants_link_preview(f"{site}/app/x y https://tienda.example.com/p/1"))
        self.wamid = "wamid.test_outgoing_desk_link"
        frappe.get_doc({
            "doctype": "WhatsApp Message",
            "type": "Outgoing",
            "to": "919900112255",
            "message": f"Borrador: {site}/crm/gastos/factura/ACC-PINV-0001",
            "message_type": "Manual",
            "content_type": "text",
            "whatsapp_account": "Test WA Msg Account",
        }).insert(ignore_permissions=True)
        self.assertIs(self._sent()["text"]["preview_url"], False)

    def test_outgoing_text_message_with_plus_number(self):
        """Test that + is stripped from phone numbers."""
        self.wamid = "wamid.test_plus_1"
        doc = frappe.get_doc({
            "doctype": "WhatsApp Message",
            "type": "Outgoing",
            "to": "+919900112256",
            "message": "Test plus strip",
            "message_type": "Manual",
            "content_type": "text",
            "whatsapp_account": "Test WA Msg Account",
        })
        doc.insert(ignore_permissions=True)

        sent_data = self._sent()
        self.assertEqual(sent_data["to"], "919900112256")

    def test_outgoing_reply_message(self):
        """Test sending a reply message includes context."""
        self.wamid = "wamid.test_reply_1"
        doc = frappe.get_doc({
            "doctype": "WhatsApp Message",
            "type": "Outgoing",
            "to": "919900112257",
            "message": "Reply test",
            "message_type": "Manual",
            "content_type": "text",
            "is_reply": 1,
            "reply_to_message_id": "wamid.original_msg_123",
            "whatsapp_account": "Test WA Msg Account",
        })
        doc.insert(ignore_permissions=True)

        sent_data = self._sent()
        self.assertIn("context", sent_data)
        self.assertEqual(sent_data["context"]["message_id"], "wamid.original_msg_123")

    def test_outgoing_image_message(self):
        """Test sending an image message."""
        self.wamid = "wamid.test_image_1"
        doc = frappe.get_doc({
            "doctype": "WhatsApp Message",
            "type": "Outgoing",
            "to": "919900112258",
            "message": "Image caption",
            "message_type": "Manual",
            "content_type": "image",
            "attach": "https://example.com/image.jpg",
            "whatsapp_account": "Test WA Msg Account",
        })
        doc.insert(ignore_permissions=True)

        sent_data = self._sent()
        self.assertEqual(sent_data["type"], "image")
        self.assertEqual(sent_data["image"]["link"], "https://example.com/image.jpg")
        self.assertEqual(sent_data["image"]["caption"], "Image caption")

    def test_outgoing_image_without_text_sends_no_caption(self):
        """A send without text stores the attachment's address as its message; the customer gets the photo alone, not the address."""
        self.wamid = "wamid.test_image_bare"
        doc = frappe.get_doc({
            "doctype": "WhatsApp Message",
            "type": "Outgoing",
            "to": "919900112258",
            "message": "https://example.com/bare.jpg",
            "message_type": "Manual",
            "content_type": "image",
            "attach": "https://example.com/bare.jpg",
            "whatsapp_account": "Test WA Msg Account",
        })
        doc.insert(ignore_permissions=True)

        self.assertEqual(self._sent()["image"], {"link": "https://example.com/bare.jpg"})
        self.assertEqual(doc.message, "https://example.com/bare.jpg")

    def test_outgoing_reaction_message(self):
        """Test sending a reaction message."""
        self.wamid = "wamid.test_reaction_1"
        doc = frappe.get_doc({
            "doctype": "WhatsApp Message",
            "type": "Outgoing",
            "to": "919900112259",
            "message": "\U0001f44d",
            "message_type": "Manual",
            "content_type": "reaction",
            "reply_to_message_id": "wamid.react_to_msg",
            "whatsapp_account": "Test WA Msg Account",
        })
        doc.insert(ignore_permissions=True)

        sent_data = self._sent()
        self.assertEqual(sent_data["type"], "reaction")
        self.assertEqual(sent_data["reaction"]["emoji"], "\U0001f44d")
        self.assertEqual(sent_data["reaction"]["message_id"], "wamid.react_to_msg")

    def test_create_whatsapp_profile_on_insert(self):
        """Test that a WhatsApp Profile is created when a message is inserted."""
        doc = frappe.get_doc({
            "doctype": "WhatsApp Message",
            "type": "Incoming",
            "from": "919900112260",
            "message": "Profile creation test",
            "message_id": "wamid.test_profile_create",
            "content_type": "text",
            "profile_name": "Test Profile User",
            "whatsapp_account": "Test WA Msg Account",
        })
        doc.insert(ignore_permissions=True)

        self.assertTrue(
            frappe.db.exists("WhatsApp Profiles", {"number": "919900112260"})
        )

    def test_update_profile_name_on_update(self):
        """Test that profile name is updated when message profile_name changes."""
        # First create a profile
        profile = frappe.get_doc({
            "doctype": "WhatsApp Profiles",
            "profile_name": "Original Name",
            "number": "919900112261",
        })
        profile.insert(ignore_permissions=True)

        # Create incoming message with new profile name
        doc = frappe.get_doc({
            "doctype": "WhatsApp Message",
            "type": "Incoming",
            "from": "919900112261",
            "message": "Update profile test",
            "message_id": "wamid.test_profile_update",
            "content_type": "text",
            "profile_name": "Updated Name",
            "whatsapp_account": "Test WA Msg Account",
        })
        doc.insert(ignore_permissions=True)

        profile.reload()
        self.assertEqual(profile.profile_name, "Updated Name")

    def test_format_number_method(self):
        """Test the format_number instance method."""
        doc = frappe.new_doc("WhatsApp Message")
        self.assertEqual(doc.format_number("+919900112233"), "919900112233")
        self.assertEqual(doc.format_number("919900112233"), "919900112233")

    def test_send_read_receipt(self):
        """Test sending a read receipt."""
        doc = frappe.get_doc({
            "doctype": "WhatsApp Message",
            "type": "Incoming",
            "from": "919900112262",
            "message": "Read receipt test",
            "message_id": "wamid.test_read_receipt",
            "content_type": "text",
            "whatsapp_account": "Test WA Msg Account",
        })
        doc.insert(ignore_permissions=True)

        with patch.object(transport, "api", wraps=transport.api) as api:
            with self.assertRaisesRegex(LegacySendBlocked, "^legacy_action_recipient_unverified$"):
                doc.send_read_receipt()

        args, kwargs = api.call_args
        self.assertEqual(args[1:], ("POST", MESSAGES_URL))
        sent_data = json.loads(kwargs["data"])
        self.assertEqual(sent_data["status"], "read")
        self.assertEqual(sent_data["message_id"], "wamid.test_read_receipt")
        self.http.assert_not_called()
        self.old_post.assert_not_called()
        self.assertNotEqual(frappe.db.get_value("WhatsApp Message", doc.name, "status"), "marked as read")

    def test_outgoing_message_api_failure(self):
        """Test that outgoing message handles API failure."""
        self.http.side_effect = None
        self.http.return_value = Response(status=400, payload={
            "error": {"code": 100, "message": "Invalid phone number", "error_user_title": "Error"}
        })

        # The fence reports Graph's rejection by its static code, not provider text.
        with self.assertRaisesRegex(frappe.ValidationError, "provider_rejected"):
            doc = frappe.get_doc({
                "doctype": "WhatsApp Message",
                "type": "Outgoing",
                "to": "919900112270",
                "message": "Fail test",
                "message_type": "Manual",
                "content_type": "text",
                "whatsapp_account": "Test WA Msg Account",
            })
            doc.insert(ignore_permissions=True)
        # The failure is Meta's answer to a request that left, not a fence hold.
        self.assertEqual(self._sent()["to"], "919900112270")

    def test_send_template_whitelisted(self):
        """Test the send_template whitelisted function."""
        self.wamid = "wamid.test_template_wl"

        # First create a template (without hooks to avoid Meta API calls)
        if not frappe.db.exists("WhatsApp Templates", "test_msg_template-en"):
            frappe.get_doc({
                "doctype": "WhatsApp Templates",
                "template_name": "test_msg_template",
                "actual_name": "test_msg_template",
                "template": "Hello {{1}}",
                "category": "TRANSACTIONAL",
                "language": frappe.db.get_value("Language", {"language_code": "en"}) or "en",
                "language_code": "en",
                "whatsapp_account": "Test WA Msg Account",
                "status": "APPROVED",
                "id": "test_template_id_123",
            }).db_insert()
            frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

        # {{1}} is filled from the reference (template contract); a template
        # variable without a mapping would block the send.
        frappe.db.set_value("WhatsApp Templates", "test_msg_template-en", "field_names", "first_name")

        from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_message.whatsapp_message import send_template
        send_template(
            to="919900112263",
            reference_doctype="User",
            reference_name="Administrator",
            template="test_msg_template-en"
        )

        self.assertTrue(
            frappe.db.exists("WhatsApp Message", {"to": "919900112263", "message_type": "Template"})
        )
        self.assertEqual(self._sent()["template"]["name"], "test_msg_template")

    def test_send_template_omits_static_buttons(self):
        """Static Call Phone / Visit Website buttons must NOT appear in the outgoing components payload — Meta rejects sub_type=phone_number and applies static buttons from the approved template automatically."""
        self.wamid = "wamid.test_buttons"

        template_name = "test_msg_buttons_template-en"
        if not frappe.db.exists("WhatsApp Templates", template_name):
            tmpl = frappe.get_doc({
                "doctype": "WhatsApp Templates",
                "template_name": "test_msg_buttons_template",
                "actual_name": "test_msg_buttons_template",
                "template": "Hello",
                "category": "TRANSACTIONAL",
                "language": frappe.db.get_value("Language", {"language_code": "en"}) or "en",
                "language_code": "en",
                "whatsapp_account": "Test WA Msg Account",
                "status": "APPROVED",
                "id": "test_template_buttons_id",
                "name": template_name,
            })
            tmpl.flags.ignore_validate = True
            tmpl.db_insert()
            # Link child rows manually — append() before the parent has a
            # name leaves parent blank, so we wire them up here.
            buttons = [
                {"button_type": "Quick Reply", "button_label": "Yes"},
                {
                    "button_type": "Call Phone",
                    "button_label": "Call Us",
                    "phone_number": "+919876543210",
                },
                {
                    "button_type": "Visit Website",
                    "button_label": "Homepage",
                    "website_url": "https://example.com",
                    "url_type": "Static",
                },
            ]
            for idx, data in enumerate(buttons, start=1):
                row = frappe.get_doc({
                    "doctype": "WhatsApp Button",
                    "parent": template_name,
                    "parenttype": "WhatsApp Templates",
                    "parentfield": "buttons",
                    "idx": idx,
                    **data,
                })
                row.db_insert()
            frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

        doc = frappe.get_doc({
            "doctype": "WhatsApp Message",
            "type": "Outgoing",
            "to": "919900112264",
            "message_type": "Template",
            "content_type": "text",
            "template": template_name,
            "whatsapp_account": "Test WA Msg Account",
        })
        doc.insert(ignore_permissions=True)

        sent_data = self._sent()
        components = sent_data["template"]["components"]
        sub_types = [c.get("sub_type") for c in components if c.get("type") == "button"]
        self.assertNotIn("phone_number", sub_types)
        self.assertNotIn("url", sub_types)  # static URL button also excluded
        self.assertIn("quick_reply", sub_types)




class TestBulkWhatsAppMessage(IntegrationTestCase):
    """Tests for Bulk WhatsApp Message doctype."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._ensure_test_account()
        cls._ensure_test_template()

    @classmethod
    def _ensure_test_account(cls):
        if not frappe.db.exists("WhatsApp Account", "Test WA Bulk Account"):
            account = frappe.get_doc({
                "doctype": "WhatsApp Account",
                "token": "test-token",
                "account_name": "Test WA Bulk Account",
                "status": "Active",
                "url": "https://graph.facebook.com",
                "version": "v17.0",
                "phone_id": PHONE_ID__bulk_whatsapp_message,
                "business_id": "bulk_test_business_id",
                "app_id": "bulk_test_app_id",
                "webhook_verify_token": "bulk_test_verify_token",
                "is_default_incoming": 1,
                "is_default_outgoing": 1,
            })
            account.insert(ignore_permissions=True)
            from frappe.utils.password import set_encrypted_password
            set_encrypted_password("WhatsApp Account", account.name, "test_bulk_token", "token")
            frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

    @classmethod
    def _ensure_test_template(cls):
        template_name = "test_bulk_template-en"
        if not frappe.db.exists("WhatsApp Templates", template_name):
            doc = frappe.get_doc({
                "doctype": "WhatsApp Templates",
                "template_name": "test_bulk_template",
                "actual_name": "test_bulk_template",
                "template": "Hello {{1}}, your bulk message",
                "sample_values": "User",
                "category": "MARKETING",
                "language": frappe.db.get_value("Language", {"language_code": "en"}) or "en",
                "language_code": "en",
                "whatsapp_account": "Test WA Bulk Account",
                "status": "APPROVED",
                "id": "test_bulk_template_id",
            })
            doc.db_insert()
            frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

    def setUp(self):
        # Set password within each test's transaction scope
        from frappe.utils.password import set_encrypted_password
        set_encrypted_password("WhatsApp Account", "Test WA Bulk Account", "test_bulk_token", "token")
        make_default_account("Test WA Bulk Account")
        # Message sends leave through the fence's own requests.request
        # (transport._message_api), not make_post_request. Double that physical
        # boundary for every test so nothing can reach Meta.
        self.wamid = "wamid.bulk_unused"
        self.http = self.enterContext(patch.object(transport.requests, "request", side_effect=self._graph))
        self.old_post = self.enterContext(patch.object(transport, "make_post_request"))

    def _graph(self, method, url, **kwargs):
        """Graph accepting the send for the exact recipient it was given."""
        to = json.loads(kwargs["data"])["to"]
        return Response(payload={"messaging_product": "whatsapp", "contacts": [{"input": to, "wa_id": to}],
                                 "messages": [{"id": self.wamid}]})

    def _sent(self):
        """Body of the single message POST that reached the physical boundary."""
        self.http.assert_called_once()
        self.old_post.assert_not_called()
        args, kwargs = self.http.call_args
        self.assertEqual(args, ("POST", MESSAGES_URL__bulk_whatsapp_message))
        return json.loads(kwargs["data"])

    def tearDown(self):
        for name in frappe.get_all("Bulk WhatsApp Message", filters={"title": ["like", "Test Bulk%"]}, pluck="name"):
            frappe.db.set_value("Bulk WhatsApp Message", name, "docstatus", 2)
            frappe.delete_doc("Bulk WhatsApp Message", name, force=True)
        frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

    def _make_bulk_message(self, **kwargs):
        """Helper to create a Bulk WhatsApp Message."""
        doc = frappe.get_doc({
            "doctype": "Bulk WhatsApp Message",
            "title": kwargs.get("title", "Test Bulk Message 1"),
            "recipient_type": kwargs.get("recipient_type", "Individual"),
            "use_template": kwargs.get("use_template", 1),
            "template": kwargs.get("template", "test_bulk_template-en"),
            "variable_type": kwargs.get("variable_type", "Common"),
            "whatsapp_account": kwargs.get("whatsapp_account", "Test WA Bulk Account"),
        })
        recipients = kwargs.get("recipients", [
            {"mobile_number": "919900112233", "recipient_name": "User 1"},
            {"mobile_number": "919900112244", "recipient_name": "User 2"},
        ])
        for r in recipients:
            doc.append("recipients", r)
        doc.insert(ignore_permissions=True)
        return doc

    def test_bulk_message_creation(self):
        """Test basic bulk message creation."""
        doc = self._make_bulk_message()
        self.assertTrue(frappe.db.exists("Bulk WhatsApp Message", doc.name))
        self.assertEqual(doc.status, "Draft")

    def test_autoname_format(self):
        """Test bulk message autoname starts with BULK-WA-."""
        doc = self._make_bulk_message(title="Test Bulk Autoname")
        self.assertTrue(doc.name.startswith("BULK-WA-"))

    def test_validate_recipients_required(self):
        """Test that at least one recipient or list is required."""
        with self.assertRaises(frappe.ValidationError):
            doc = frappe.get_doc({
                "doctype": "Bulk WhatsApp Message",
                "title": "Test Bulk No Recipients",
                "recipient_type": "Individual",
                "use_template": 1,
                "template": "test_bulk_template-en",
                "whatsapp_account": "Test WA Bulk Account",
            })
            # No recipients added
            doc.insert(ignore_permissions=True)

    def test_recipient_count_set_on_validate(self):
        """Test that recipient_count is set during validation."""
        doc = self._make_bulk_message(title="Test Bulk Count")
        self.assertEqual(doc.recipient_count, 2)

    def test_on_submit_queues_messages(self):
        """Test that submitting queues the messages."""
        doc = self._make_bulk_message(title="Test Bulk Submit")
        # Keep the jobs in this process: a worker running them would send with
        # no double in place.
        with patch(
            "frappe_whatsapp.frappe_whatsapp.doctype.bulk_whatsapp_message.bulk_whatsapp_message.frappe.enqueue_doc"
        ) as mock_enqueue:
            doc.submit()
        doc.reload()
        self.assertEqual(doc.status, "Queued")
        self.assertEqual(
            [(c.args[2], c.kwargs["recipient"].mobile_number) for c in mock_enqueue.call_args_list],
            [("create_single_message", "919900112233"), ("create_single_message", "919900112244")],
        )

    def test_create_single_message(self):
        """Test creating a single message from bulk."""
        self.wamid = "wamid.bulk_single_1"
        doc = self._make_bulk_message(title="Test Bulk Single")

        recipient = {
            "mobile_number": "919900112255",
            "recipient_name": "Single Test",
            "recipient_data": json.dumps({"name": "Single Test"}),
        }
        doc.create_single_message(recipient)

        self.assertTrue(
            frappe.db.exists("WhatsApp Message", {
                "to": "919900112255",
                "bulk_message_reference": doc.name,
                "message_id": "wamid.bulk_single_1",
            })
        )
        self.assertEqual(self._sent()["type"], "template")

    def test_get_progress(self):
        """Test get_progress returns correct structure."""
        doc = self._make_bulk_message(title="Test Bulk Progress")
        progress = doc.get_progress()
        self.assertIn("total", progress)
        self.assertIn("sent", progress)
        self.assertIn("failed", progress)
        self.assertIn("queued", progress)
        self.assertIn("percent", progress)
        self.assertEqual(progress["total"], 2)

    def test_retry_failed(self):
        """Test retry_failed enqueues each failed message for re-send."""
        doc = self._make_bulk_message(title="Test Bulk Retry")
        # Create a failed message referencing this bulk
        failed_msg = frappe.get_doc({
            "doctype": "WhatsApp Message",
            "type": "Outgoing",
            "to": "919900112266",
            "message": "Failed msg",
            "message_type": "Manual",
            "content_type": "text",
            "status": "Failed",
            "bulk_message_reference": doc.name,
            "whatsapp_account": "Test WA Bulk Account",
            "message_id": "wamid.failed_bulk_1",
        })
        failed_msg.flags.ignore_validate = True
        failed_msg.db_insert()
        frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

        with patch(
            "frappe_whatsapp.frappe_whatsapp.doctype.bulk_whatsapp_message.bulk_whatsapp_message.frappe.enqueue_doc"
        ) as mock_enqueue:
            doc.retry_failed()
            mock_enqueue.assert_called_once()
            call_kwargs = mock_enqueue.call_args.kwargs
            self.assertEqual(call_kwargs.get("message_name"), failed_msg.name)

    def test_resend_single_message(self):
        """Test the worker entry actually re-sends and persists Success."""
        self.wamid = "wamid.bulk_retry_1"

        doc = self._make_bulk_message(title="Test Bulk Resend Single")
        failed_msg = frappe.get_doc({
            "doctype": "WhatsApp Message",
            "type": "Outgoing",
            "to": "919900112277",
            "message": "Failed msg",
            "message_type": "Manual",
            "content_type": "text",
            "status": "Failed",
            "bulk_message_reference": doc.name,
            "whatsapp_account": "Test WA Bulk Account",
            "message_id": "wamid.failed_bulk_2",
        })
        failed_msg.flags.ignore_validate = True
        failed_msg.db_insert()
        frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

        doc.resend_single_message(failed_msg.name)

        failed_msg.reload()
        self.assertEqual(failed_msg.status, "Success")
        self.assertEqual(failed_msg.message_id, "wamid.bulk_retry_1")
        self.assertEqual(self._sent()["to"], "919900112277")

    def test_validate_with_recipient_list(self):
        """Test validation with recipient_list type."""
        # Create a recipient list first
        rec_list = frappe.get_doc({
            "doctype": "WhatsApp Recipient List",
            "list_name": "Test Recipient Bulk List",
        })
        rec_list.append("recipients", {"mobile_number": "919900112277", "recipient_name": "List User"})
        rec_list.insert(ignore_permissions=True)

        doc = frappe.get_doc({
            "doctype": "Bulk WhatsApp Message",
            "title": "Test Bulk With List",
            "recipient_type": "Recipient List",
            "recipient_list": rec_list.name,
            "use_template": 1,
            "template": "test_bulk_template-en",
            "whatsapp_account": "Test WA Bulk Account",
        })
        doc.insert(ignore_permissions=True)
        self.assertEqual(doc.recipient_count, 1)

        # Cleanup
        frappe.delete_doc("WhatsApp Recipient List", rec_list.name, force=True)




class TestBulkMessagingUtils(IntegrationTestCase):
    """Tests for bulk messaging utility functions."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._ensure_test_account()
        cls._ensure_test_template()
        cls._ensure_test_user_with_mobile()

    @classmethod
    def _ensure_test_account(cls):
        if not frappe.db.exists("WhatsApp Account", "Test WA BulkUtil Account"):
            account = frappe.get_doc({
                "doctype": "WhatsApp Account",
                "token": "test-token",
                "account_name": "Test WA BulkUtil Account",
                "status": "Active",
                "url": "https://graph.facebook.com",
                "version": "v17.0",
                "phone_id": "bulkutil_test_phone_id",
                "business_id": "bulkutil_test_business_id",
                "app_id": "bulkutil_test_app_id",
                "webhook_verify_token": "bulkutil_test_verify_token",
                "is_default_incoming": 1,
                "is_default_outgoing": 1,
            })
            account.insert(ignore_permissions=True)
            frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

    @classmethod
    def _ensure_test_template(cls):
        template_name = "test_bulkutil_template-en"
        if not frappe.db.exists("WhatsApp Templates", template_name):
            doc = frappe.get_doc({
                "doctype": "WhatsApp Templates",
                "template_name": "test_bulkutil_template",
                "actual_name": "test_bulkutil_template",
                "template": "Hello {{1}}",
                "sample_values": "User",
                "category": "MARKETING",
                "language": frappe.db.get_value("Language", {"language_code": "en"}) or "en",
                "language_code": "en",
                "whatsapp_account": "Test WA BulkUtil Account",
                "status": "APPROVED",
                "id": "test_bulkutil_template_id",
            })
            doc.db_insert()
            frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

    @classmethod
    def _ensure_test_user_with_mobile(cls):
        """Ensure there's at least one user with mobile_no set for import tests."""
        if not frappe.db.get_value("User", "Administrator", "mobile_no"):
            frappe.db.set_value("User", "Administrator", "mobile_no", "919900000001")
            frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

    def setUp(self):
        # Set password within each test's transaction scope
        from frappe.utils.password import set_encrypted_password
        set_encrypted_password("WhatsApp Account", "Test WA BulkUtil Account", "test_bulkutil_token", "token")
        make_default_account("Test WA BulkUtil Account")

    def tearDown(self):
        for name in frappe.get_all("Bulk WhatsApp Message", filters={"title": ["like", "Test BulkUtil%"]}, pluck="name"):
            frappe.db.set_value("Bulk WhatsApp Message", name, "docstatus", 2)
            frappe.delete_doc("Bulk WhatsApp Message", name, force=True)
        for name in frappe.get_all("WhatsApp Recipient List", filters={"list_name": ["like", "Test BulkUtil%"]}, pluck="name"):
            frappe.delete_doc("WhatsApp Recipient List", name, force=True)
        frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

    def _make_bulk_message(self, title="Test BulkUtil Msg"):
        """Create a bulk message for testing."""
        doc = frappe.get_doc({
            "doctype": "Bulk WhatsApp Message",
            "title": title,
            "recipient_type": "Individual",
            "use_template": 1,
            "template": "test_bulkutil_template-en",
            "variable_type": "Common",
            "whatsapp_account": "Test WA BulkUtil Account",
        })
        doc.append("recipients", {"mobile_number": "919900112233", "recipient_name": "User 1"})
        doc.append("recipients", {"mobile_number": "919900112244", "recipient_name": "User 2"})
        doc.insert(ignore_permissions=True)
        return doc

    def test_get_progress(self):
        """Test get_progress whitelisted function."""
        doc = self._make_bulk_message(title="Test BulkUtil Progress")
        progress = get_progress(doc.name)
        self.assertIn("total", progress)
        self.assertEqual(progress["total"], 2)

    @patch("frappe_whatsapp.transport.make_post_request")
    def test_retry_failed_util(self, mock_post):
        """Test retry_failed whitelisted function."""
        mock_post.return_value = {"messages": [{"id": "wamid.retry_util_1"}]}
        doc = self._make_bulk_message(title="Test BulkUtil Retry")

        # Create a failed message
        failed_msg = frappe.get_doc({
            "doctype": "WhatsApp Message",
            "type": "Outgoing",
            "to": "919900112255",
            "message": "Failed util msg",
            "message_type": "Manual",
            "content_type": "text",
            "status": "Failed",
            "bulk_message_reference": doc.name,
            "whatsapp_account": "Test WA BulkUtil Account",
            "message_id": "wamid.failed_util_1",
        })
        failed_msg.flags.ignore_validate = True
        failed_msg.db_insert()
        frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

        result = retry_failed(doc.name)
        self.assertTrue(result)

    def test_import_recipients(self):
        """Test import_recipients whitelisted function."""
        rec_list = frappe.get_doc({
            "doctype": "WhatsApp Recipient List",
            "list_name": "Test BulkUtil Import List",
        })
        rec_list.append("recipients", {"mobile_number": "placeholder"})
        rec_list.insert(ignore_permissions=True)

        count = import_recipients(
            list_name=rec_list.name,
            doctype="User",
            mobile_field="mobile_no",
            name_field="full_name",
            filters=json.dumps({"mobile_no": ["is", "set"]}),
            limit=5,
        )
        self.assertGreater(count, 0)

    def test_import_recipients_with_string_filters(self):
        """Test import_recipients handles string filters."""
        rec_list = frappe.get_doc({
            "doctype": "WhatsApp Recipient List",
            "list_name": "Test BulkUtil Import Str",
        })
        rec_list.append("recipients", {"mobile_number": "placeholder"})
        rec_list.insert(ignore_permissions=True)

        # Pass filters as string (as it would come from a whitelisted call)
        count = import_recipients(
            list_name=rec_list.name,
            doctype="User",
            mobile_field="mobile_no",
            filters='{"mobile_no": ["is", "set"]}',
            limit=5,
        )
        self.assertGreater(count, 0)


def _template(name, body, field_names="", sample_values="", actual_name=None):
	"""A local template row, inserted without hooks (no Meta round-trip)."""
	if frappe.db.exists("WhatsApp Templates", name):
		frappe.delete_doc("WhatsApp Templates", name, force=True, ignore_permissions=True)
	doc = frappe.get_doc({
		"doctype": "WhatsApp Templates",
		"name": name,
		"template_name": name,
		"actual_name": actual_name or name,
		"template": body,
		"field_names": field_names,
		"sample_values": sample_values,
		"category": "UTILITY",
		"language_code": "es_MX",
		"status": "APPROVED",
	})
	doc.db_insert()
	return name




def _provider(values, keys=None):
	keys = keys or {k: k.replace("_", " ").capitalize() for k in values}
	return {"keys": keys, "resolve": lambda doc, wanted: {k: values.get(k) for k in wanted}}




@contextmanager
def _registry(providers=None, defaults=None):
	with patch.object(tv, "providers", side_effect=lambda dt: (providers or {}).get(dt, [])), \
		patch.object(tv, "default_mappings", return_value=defaults or {}):
		yield




class TestTemplateVars(IntegrationTestCase):
	def tearDown(self):
		for name in frappe.get_all("WhatsApp Templates", filters={"name": ["like", f"{PREFIX}%"]}, pluck="name"):
			frappe.db.delete("WhatsApp Templates", name)
		# seed_default_mappings(apply=1) commits; so must the cleanup.
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- undo fixtures an applied seed committed

	def test_render_fills_by_index_whatever_the_order_in_the_body(self):
		body = "Gracias {{1}}. Entregamos tu {{3}} (folio {{2}})."
		self.assertEqual(
			tv.render(body, {"1": "Ana", "2": "RO-1", "3": "iPhone 11"}),
			"Gracias Ana. Entregamos tu iPhone 11 (folio RO-1).",
		)
		self.assertEqual(tv.render(body, {"1": "Ana"}), "Gracias Ana. Entregamos tu {{3}} (folio {{2}}).")

	def test_mapping_resolves_from_providers_in_placeholder_order(self):
		tpl = _template(f"{PREFIX}entregado", "Gracias {{1}}. Tu {{3}} (folio {{2}}).",
			field_names="customer_first_name,repair_order,device_model")
		values = {"customer_first_name": "Ana", "repair_order": "RO-9", "device_model": "Moto G"}
		with _registry({"User": [_provider(values)]}):
			result = tv.resolve(tpl, frappe.get_doc("User", "Administrator"))
		self.assertTrue(result.ok)
		self.assertEqual(result.values, {"1": "Ana", "2": "RO-9", "3": "Moto G"})
		self.assertEqual(result.text, "Gracias Ana. Tu Moto G (folio RO-9).")
		self.assertEqual(list(json.loads(result.body_param())), ["1", "2", "3"])

	def test_context_wins_over_providers(self):
		tpl = _template(f"{PREFIX}ctx", "Hola {{1}}", field_names="customer_first_name")
		with _registry({"User": [_provider({"customer_first_name": "Ana"})]}):
			result = tv.resolve(tpl, frappe.get_doc("User", "Administrator"), context={"customer_first_name": "Beto"})
		self.assertEqual(result.values, {"1": "Beto"})

	def test_missing_value_is_named_and_left_visible(self):
		tpl = _template(f"{PREFIX}miss", "Hola {{1}}, tu orden {{2}}.", field_names="customer_first_name,repair_order")
		keys = {"customer_first_name": "Customer first name", "repair_order": "Repair order folio"}
		with _registry({"User": [_provider({"customer_first_name": "Ana", "repair_order": ""}, keys)]}):
			result = tv.resolve(tpl, frappe.get_doc("User", "Administrator"))
		self.assertFalse(result.ok)
		self.assertEqual([m["index"] for m in result.missing], [2])
		self.assertIn("Repair order folio", result.reason())
		self.assertEqual(result.text, "Hola Ana, tu orden {{2}}.")

	def test_a_provider_key_without_value_never_falls_back_to_a_field(self):
		tpl = _template(f"{PREFIX}owned", "Hola {{1}}", field_names="first_name")
		with _registry({"User": [_provider({"first_name": ""})]}):
			result = tv.resolve(tpl, frappe.get_doc("User", "Administrator"))
		self.assertFalse(result.ok, "User.first_name must not stand in for the provider's key")

	def test_meta_sample_values_are_never_used(self):
		tpl = _template(f"{PREFIX}sample", "Hola {{1}}, folio {{2}}.", sample_values="Juan,REP-2026-0001")
		with _registry():
			result = tv.resolve(tpl, frappe.get_doc("User", "Administrator"))
		self.assertEqual(len(result.missing), 2)
		self.assertNotIn("Juan", result.text)
		self.assertNotIn("REP-2026-0001", result.text)

	def test_shipped_default_stands_in_for_an_empty_mapping(self):
		tpl = _template(f"{PREFIX}dflt", "Hola {{1}}", actual_name=f"{PREFIX}shipped")
		with _registry({"User": [_provider({"customer_first_name": "Ana"})]}, {f"{PREFIX}shipped": "customer_first_name"}):
			self.assertEqual(tv.resolve(tpl, frappe.get_doc("User", "Administrator")).values, {"1": "Ana"})

	def test_default_with_other_variable_count_is_not_guessed(self):
		tpl = _template(f"{PREFIX}count", "Hola {{1}} {{2}}", actual_name=f"{PREFIX}shipped")
		with _registry({}, {f"{PREFIX}shipped": "customer_first_name"}):
			self.assertEqual(tv.tokens_for(frappe.db.get_value("WhatsApp Templates", tpl, "*", as_dict=True)), [])

	def test_fieldname_tokens_read_the_record_but_never_secrets(self):
		tpl = _template(f"{PREFIX}field", "Hola {{1}} {{2}}", field_names="first_name,new_password")
		with _registry():
			result = tv.resolve(tpl, frappe.get_doc("User", "Administrator"))
		self.assertEqual(result.values.get("1"), frappe.db.get_value("User", "Administrator", "first_name"))
		self.assertEqual([m["index"] for m in result.missing], [2])

	def test_amounts_and_dates_use_site_formats(self):
		self.assertEqual(tv.format_value(tv.Money(850, "MXN"), "number"), frappe.utils.fmt_money(850))
		self.assertEqual(tv.format_value(tv.Money(850, "MXN")), frappe.utils.fmt_money(850, currency="MXN"))
		self.assertTrue(tv.format_value(date(2026, 7, 15)))
		self.assertIn("2026", tv.format_value(date(2026, 7, 15)))

	def test_check_values_blocks_empty_slots(self):
		tpl = _template(f"{PREFIX}chk", "Hola {{1}}, {{2}}")
		with _registry():
			self.assertFalse(tv.check_values(tpl, {"1": "Ana", "2": " "}).ok)
			self.assertFalse(tv.check_values(tpl, {"1": "Ana"}).ok)
			self.assertTrue(tv.check_values(tpl, {"2": "b", "1": "a"}).ok)

	def test_seed_fills_only_empty_mappings_and_only_on_apply(self):
		empty = _template(f"{PREFIX}seed_a", "Hola {{1}}", actual_name=f"{PREFIX}seed_a")
		mapped = _template(f"{PREFIX}seed_b", "Hola {{1}}", field_names="first_name", actual_name=f"{PREFIX}seed_b")
		wrong = _template(f"{PREFIX}seed_c", "Hola {{1}} {{2}}", actual_name=f"{PREFIX}seed_c")
		defaults = {f"{PREFIX}seed_a": "customer_first_name", f"{PREFIX}seed_b": "customer_first_name",
			f"{PREFIX}seed_c": "customer_first_name"}
		with _registry({}, defaults):
			tv.seed_default_mappings(apply=0, verbose=0)
			self.assertFalse(frappe.db.get_value("WhatsApp Templates", empty, "field_names"))
			report = {r["template"]: r for r in tv.seed_default_mappings(apply=1, verbose=0)}
		self.assertEqual(frappe.db.get_value("WhatsApp Templates", empty, "field_names"), "customer_first_name")
		self.assertEqual(frappe.db.get_value("WhatsApp Templates", mapped, "field_names"), "first_name")
		self.assertFalse(frappe.db.get_value("WhatsApp Templates", wrong, "field_names"))
		self.assertEqual(report[mapped]["action"], "kept (tenant mapping)")
		self.assertTrue(report[wrong]["action"].startswith("skipped"))




class TestSendTemplateUsesTheContract(IntegrationTestCase):
	"""The Cloud API send reads the same contract; a gap blocks before Graph."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		TestWhatsAppMessage._ensure_test_account()

	setUp = TestWhatsAppMessage.setUp
	_graph = TestWhatsAppMessage._graph
	_sent = TestWhatsAppMessage._sent

	def _message(self, template, **extra):
		return frappe.get_doc({
			"doctype": "WhatsApp Message", "type": "Outgoing", "to": "919900112290",
			"message_type": "Template", "content_type": "text", "template": template,
			"whatsapp_account": "Test WA Msg Account", **extra,
		})

	def tearDown(self):
		TestWhatsAppMessage.tearDown(self)
		for name in frappe.get_all("WhatsApp Templates", filters={"name": ["like", f"{PREFIX}%"]}, pluck="name"):
			frappe.db.delete("WhatsApp Templates", name)

	def test_explicit_values_go_out_in_numeric_order(self):
		self.wamid = "wamid.tv_order"
		tpl = _template(f"{PREFIX}send_order", "Tu {{3}} (folio {{2}}), {{1}}.")
		self._message(tpl, body_param=json.dumps({"3": "Moto G", "1": "Ana", "2": "RO-1"})).insert(ignore_permissions=True)
		params = [p["text"] for p in self._sent()["template"]["components"][0]["parameters"]]
		self.assertEqual(params, ["Ana", "RO-1", "Moto G"])

	def test_mapping_is_resolved_on_the_reference(self):
		self.wamid = "wamid.tv_ref"
		tpl = _template(f"{PREFIX}send_ref", "Hola {{1}}", field_names="first_name")
		self._message(tpl, reference_doctype="User", reference_name="Administrator").insert(ignore_permissions=True)
		params = [p["text"] for p in self._sent()["template"]["components"][0]["parameters"]]
		self.assertEqual(params, [frappe.db.get_value("User", "Administrator", "first_name")])

	def test_a_missing_value_blocks_the_send(self):
		tpl = _template(f"{PREFIX}send_gap", "Hola {{1}}, folio {{2}}", sample_values="Juan,REP-2026-0001")
		with self.assertRaisesRegex(frappe.ValidationError, "cannot be filled"):
			self._message(tpl, reference_doctype="User", reference_name="Administrator").insert(ignore_permissions=True)
		with self.assertRaisesRegex(frappe.ValidationError, "cannot be filled"):
			self._message(tpl, body_param=json.dumps({"1": "Ana", "2": ""})).insert(ignore_permissions=True)
		self.http.assert_not_called()

	def test_explicit_body_param_wins_over_mapping_and_reference(self):
		"""Campaign steps (doco_marketing) send their own values with a reference."""
		self.wamid = "wamid.tv_priority"
		tpl = _template(f"{PREFIX}send_prio", "Hola {{1}}", field_names="first_name")
		self._message(tpl, reference_doctype="User", reference_name="Administrator",
			body_param=json.dumps({"1": "Campaña"})).insert(ignore_permissions=True)
		params = [p["text"] for p in self._sent()["template"]["components"][0]["parameters"]]
		self.assertEqual(params, ["Campaña"])

	def test_a_template_without_variables_sends_zero_parameters(self):
		"""Zero-variable campaign templates go out with a reference and no body_param."""
		self.wamid = "wamid.tv_zero"
		tpl = _template(f"{PREFIX}send_zero", "Ya abrimos, te esperamos.", sample_values="Juan")
		self._message(tpl, reference_doctype="User", reference_name="Administrator").insert(ignore_permissions=True)
		self.assertEqual(self._sent()["template"]["components"][0]["parameters"], [])




class TestWhatsAppTemplates(IntegrationTestCase):
    """Tests for WhatsApp Templates doctype."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._ensure_test_account()

    @classmethod
    def _ensure_test_account(cls):
        if not frappe.db.exists("WhatsApp Account", "Test WA Tmpl Account"):
            account = frappe.get_doc({
                "doctype": "WhatsApp Account",
                "token": "test-token",
                "account_name": "Test WA Tmpl Account",
                "status": "Active",
                "url": "https://graph.facebook.com",
                "version": "v17.0",
                "phone_id": "tmpl_test_phone_id",
                "business_id": "tmpl_test_business_id",
                "app_id": "tmpl_test_app_id",
                "webhook_verify_token": "tmpl_test_verify_token",
                "is_default_incoming": 1,
                "is_default_outgoing": 1,
            })
            account.insert(ignore_permissions=True)
            frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

    def setUp(self):
        # Set password within each test's transaction scope
        from frappe.utils.password import set_encrypted_password
        set_encrypted_password("WhatsApp Account", "Test WA Tmpl Account", "test_tmpl_token", "token")
        make_default_account("Test WA Tmpl Account")

    def tearDown(self):
        # Use SQL-level delete to avoid triggering on_trash (which calls get_settings)
        frappe.db.delete("WhatsApp Templates", {"template_name": ["like", "test_tmpl_%"]})
        frappe.db.delete("WhatsApp Templates", {"template_name": ["like", "test_msg_template%"]})
        frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

    def _make_template_without_hooks(self, **kwargs):
        """Create a template directly in DB to avoid Meta API calls."""
        template_name = kwargs.get("template_name", "test_tmpl_basic")
        language_code = kwargs.get("language_code", "en")
        doc = frappe.get_doc({
            "doctype": "WhatsApp Templates",
            "template_name": template_name,
            "actual_name": template_name.lower().replace(" ", "_"),
            "template": kwargs.get("template", "Hello {{1}}"),
            "category": kwargs.get("category", "TRANSACTIONAL"),
            "language": kwargs.get("language", frappe.db.get_value("Language", {"language_code": "en"}) or "en"),
            "language_code": language_code,
            "whatsapp_account": kwargs.get("whatsapp_account", "Test WA Tmpl Account"),
            "status": kwargs.get("status", "APPROVED"),
            "id": kwargs.get("id", f"tmpl_id_{template_name}"),
            "header_type": kwargs.get("header_type", ""),
            "header": kwargs.get("header", ""),
            "footer": kwargs.get("footer", ""),
            "sample_values": kwargs.get("sample_values", ""),
        })
        doc.db_insert()
        frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries
        return frappe.get_doc("WhatsApp Templates", doc.name)

    def test_template_autoname(self):
        """Test template autoname format: template_name-language_code."""
        doc = self._make_template_without_hooks(template_name="test_tmpl_autoname")
        self.assertEqual(doc.name, "test_tmpl_autoname-en")

    @patch("frappe_whatsapp.transport.make_post_request")
    def test_language_code_set_on_validate(self, mock_post):
        """Test language_code is derived from language field on validate."""
        mock_post.return_value = {}
        doc = self._make_template_without_hooks(template_name="test_tmpl_langcode")
        doc.language_code = ""
        doc.language = frappe.db.get_value("Language", {"language_code": "en"}) or "en"
        doc.validate()
        self.assertTrue(len(doc.language_code) > 0)

    def test_set_whatsapp_account_default(self):
        """Test whatsapp_account is set to default if missing."""
        doc = self._make_template_without_hooks(
            template_name="test_tmpl_default_acct",
            whatsapp_account=""
        )
        doc.whatsapp_account = ""
        doc.set_whatsapp_account()
        self.assertTrue(len(doc.whatsapp_account) > 0)

    def test_read_local_file_uses_file_doctype(self):
        """_read_local_file resolves through the File doctype, not raw paths."""
        doc = self._make_template_without_hooks(template_name="test_tmpl_path")

        mock_file = MagicMock()
        mock_file.get_content.return_value = b"binary-content"
        with patch("frappe.get_doc", return_value=mock_file) as mock_get_doc:
            content = doc._read_local_file("/files/test_image.png")

        self.assertEqual(content, b"binary-content")
        mock_get_doc.assert_called_once_with("File", {"file_url": "/files/test_image.png"})

    def test_get_header_text(self):
        """Test get_header for TEXT header type."""
        doc = self._make_template_without_hooks(
            template_name="test_tmpl_hdr_text",
            header_type="TEXT",
            header="Order Update"
        )
        header = doc.get_header()
        self.assertEqual(header["type"], "header")
        self.assertEqual(header["format"], "TEXT")
        self.assertEqual(header["text"], "Order Update")

    def test_get_header_text_with_sample(self):
        """Test get_header for TEXT header with sample values."""
        doc = self._make_template_without_hooks(
            template_name="test_tmpl_hdr_sample",
            header_type="TEXT",
            header="Hello {{1}}",
            sample_values="John"
        )
        doc.sample = "John"
        header = doc.get_header()
        self.assertEqual(header["format"], "TEXT")
        self.assertIn("example", header)
        self.assertEqual(header["example"]["header_text"], ["John"])

    def test_get_settings(self):
        """Test get_settings loads WhatsApp Account credentials."""
        doc = self._make_template_without_hooks(template_name="test_tmpl_settings")
        doc.get_settings()
        self.assertEqual(doc._url, "https://graph.facebook.com")
        self.assertEqual(doc._version, "v17.0")
        self.assertEqual(doc._business_id, "tmpl_test_business_id")

    @patch("frappe_whatsapp.transport.make_post_request")
    def test_after_insert_creates_template_on_meta(self, mock_post):
        """Test after_insert sends template to Meta API."""
        mock_post.return_value = {
            "id": "new_template_id_123",
            "status": "PENDING",
        }

        doc = frappe.get_doc({
            "doctype": "WhatsApp Templates",
            "template_name": "test_tmpl_insert",
            "template": "Test body {{1}}",
            "sample_values": "World",
            "category": "TRANSACTIONAL",
            "language": frappe.db.get_value("Language", {"language_code": "en"}) or "en",
            "language_code": "en",
            "whatsapp_account": "Test WA Tmpl Account",
        })
        doc.insert(ignore_permissions=True)

        self.assertTrue(mock_post.called)
        call_args = mock_post.call_args
        sent_data = json.loads(call_args.kwargs.get("data", call_args[1].get("data", "")))
        self.assertEqual(sent_data["name"], "test_tmpl_insert")
        self.assertEqual(sent_data["language"], "en")
        self.assertEqual(sent_data["category"], "TRANSACTIONAL")
        self.assertTrue(any(c["type"] == "BODY" for c in sent_data["components"]))

    @patch("frappe_whatsapp.transport.make_post_request")
    def test_after_insert_with_footer(self, mock_post):
        """Test template creation includes footer in components."""
        mock_post.return_value = {"id": "tmpl_footer_id", "status": "PENDING"}

        doc = frappe.get_doc({
            "doctype": "WhatsApp Templates",
            "template_name": "test_tmpl_footer",
            "template": "Body text",
            "footer": "Reply STOP to opt out",
            "category": "MARKETING",
            "language": frappe.db.get_value("Language", {"language_code": "en"}) or "en",
            "language_code": "en",
            "whatsapp_account": "Test WA Tmpl Account",
        })
        doc.insert(ignore_permissions=True)

        call_args = mock_post.call_args
        sent_data = json.loads(call_args.kwargs.get("data", call_args[1].get("data", "")))
        footer_components = [c for c in sent_data["components"] if c["type"] == "FOOTER"]
        self.assertEqual(len(footer_components), 1)
        self.assertEqual(footer_components[0]["text"], "Reply STOP to opt out")

    @patch("frappe_whatsapp.transport.make_post_request")
    def test_after_insert_with_buttons(self, mock_post):
        """Test template creation includes buttons."""
        mock_post.return_value = {"id": "tmpl_btn_id", "status": "PENDING"}

        doc = frappe.get_doc({
            "doctype": "WhatsApp Templates",
            "template_name": "test_tmpl_buttons",
            "template": "Click below",
            "category": "TRANSACTIONAL",
            "language": frappe.db.get_value("Language", {"language_code": "en"}) or "en",
            "language_code": "en",
            "whatsapp_account": "Test WA Tmpl Account",
        })
        doc.append("buttons", {
            "button_type": "Quick Reply",
            "button_label": "Yes",
        })
        doc.append("buttons", {
            "button_type": "Visit Website",
            "button_label": "Visit",
            "website_url": "https://example.com",
            "url_type": "Static",
        })
        doc.insert(ignore_permissions=True)

        call_args = mock_post.call_args
        sent_data = json.loads(call_args.kwargs.get("data", call_args[1].get("data", "")))
        button_components = [c for c in sent_data["components"] if c["type"] == "BUTTONS"]
        self.assertEqual(len(button_components), 1)
        buttons = button_components[0]["buttons"]
        self.assertEqual(len(buttons), 2)
        self.assertEqual(buttons[0]["type"], "QUICK_REPLY")
        self.assertEqual(buttons[1]["type"], "URL")

    @patch("frappe_whatsapp.transport.make_post_request")
    @patch("frappe_whatsapp.transport.make_request")
    def test_on_trash_deletes_from_meta(self, mock_request, mock_post):
        """Test on_trash calls Meta API to delete template."""
        mock_post.return_value = {"id": "tmpl_trash_id", "status": "PENDING"}

        doc = frappe.get_doc({
            "doctype": "WhatsApp Templates",
            "template_name": "test_tmpl_trash",
            "template": "Delete me",
            "category": "TRANSACTIONAL",
            "language": frappe.db.get_value("Language", {"language_code": "en"}) or "en",
            "language_code": "en",
            "whatsapp_account": "Test WA Tmpl Account",
        })
        doc.insert(ignore_permissions=True)

        mock_request.return_value = {}
        doc.delete()

        # Verify DELETE was called on Meta API
        self.assertTrue(mock_request.called)
        delete_call = mock_request.call_args
        self.assertEqual(delete_call[0][0], "DELETE")
        self.assertIn("message_templates", delete_call[0][1])

    @patch("frappe.model.document.Document.get_password", return_value="mock_token")
    @patch("frappe_whatsapp.transport.make_request")
    @patch("frappe_whatsapp.transport.make_post_request")
    def test_fetch_templates_from_meta(self, mock_post, mock_get, mock_get_password):
        """Test the fetch whitelisted function."""
        mock_get.return_value = {
            "data": [
                {
                    "name": "test_tmpl_fetched",
                    "status": "APPROVED",
                    "language": "en",
                    "category": "UTILITY",
                    "id": "fetched_tmpl_id",
                    "components": [
                        {"type": "BODY", "text": "Hello {{1}}, your order is ready"},
                        {"type": "FOOTER", "text": "Thank you"},
                    ]
                }
            ]
        }

        from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates import fetch
        result = fetch()
        self.assertEqual(result, "Successfully fetched templates from meta")

        # its English and Spanish are two records, and one Meta stops listing is no longer usable
        gone = self._make_template_without_hooks(template_name="test_tmpl_gone")
        frappe.db.set_value("WhatsApp Templates", gone.name, "creation", "2026-01-01")
        first = mock_get.return_value["data"][0]
        first["components"][0]["example"] = {"body_text": [["Ana, sí"]]}
        mock_get.return_value["data"].append({**first, "language": "es_MX", "id": "fetched_tmpl_id_es"})
        fetch()
        rows = frappe.get_all(
            "WhatsApp Templates", filters={"actual_name": "test_tmpl_fetched"},
            fields=["name", "id", "language_code", "sample_values"], order_by="language_code",
        )
        self.assertEqual([(r.name, r.id, r.language_code) for r in rows], [
            ("test_tmpl_fetched-en", "fetched_tmpl_id", "en"),
            ("test_tmpl_fetched__es_MX-es_MX", "fetched_tmpl_id_es", "es_MX"),
        ])
        self.assertEqual({r.sample_values for r in rows}, {'["Ana, sí"]'})
        self.assertEqual(frappe.db.get_value("WhatsApp Templates", gone.name, "status"), "MISSING")

    @patch("frappe_whatsapp.transport.make_request")
    def test_a_template_a_message_used_is_not_deleted_at_meta(self, mock_request):
        doc = self._make_template_without_hooks(template_name="test_tmpl_used")
        message = frappe.get_doc({"doctype": "WhatsApp Message", "type": "Outgoing", "to": "5215550000001", "template": doc.name,
                                  "message": "x", "content_type": "text"})
        message.db_insert()
        with self.assertRaises(frappe.LinkExistsError):
            doc.delete()
        mock_request.assert_not_called()
        frappe.db.delete("WhatsApp Message", {"name": message.name})

    def test_upsert_doc_without_hooks(self):
        """Test upsert_doc_without_hooks inserts and updates correctly."""
        from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates import upsert_doc_without_hooks

        doc = self._make_template_without_hooks(template_name="test_tmpl_upsert")

        # Update template text
        doc.template = "Updated body text"
        upsert_doc_without_hooks(doc, "WhatsApp Button", "buttons")

        doc.reload()
        self.assertEqual(doc.template, "Updated body text")




def _ensure_account(mode: str, token: str | None = "test-token") -> str:
	if frappe.db.exists("WhatsApp Account", _ACCOUNT):
		frappe.delete_doc("WhatsApp Account", _ACCOUNT, force=1, ignore_permissions=True)
	doc = frappe.get_doc({
		# NB: no "token" key here on purpose — token is applied below only when
		# the caller asks for one, so the token=None case genuinely has none and
		# test_live_without_token_fails_closed tests something real.
		"doctype": "WhatsApp Account",
		"account_name": _ACCOUNT,
		"status": "Active",
		"mode": mode,
		"url": _GRAPH,
		"version": "v19.0",
		"phone_id": "1234567890",
		"business_id": "biz-1",
		"app_id": "app-1",
	})
	if token:
		doc.token = token
	doc.flags.ignore_mandatory = True
	doc.insert(ignore_permissions=True)
	frappe.db.commit()
	return doc.name




class TestDemoModeSuppressesEgress(unittest.TestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.name = _ensure_account(transport.MODE_DEMO)

	def tearDown(self):
		frappe.delete_doc("WhatsApp Account", self.name, force=1, ignore_permissions=True)
		frappe.db.commit()

	def test_demo_never_performs_http(self):
		"""The whole point. If either of these is called, a prospect's phone could receive a real message during a sales demo."""
		url = f"{_GRAPH}/v19.0/1234567890/messages"
		with patch.object(transport, "make_post_request") as mp, \
			patch.object(transport, "make_request") as mr, \
			patch.object(transport.requests, "request") as rq:
			transport.api(self.name, "POST", url, data='{"to":"5215550001111"}')
			transport.raw(self.name, "GET", url)
			mp.assert_not_called()
			mr.assert_not_called()
			rq.assert_not_called()

	def test_demo_message_response_is_meta_shaped(self):
		url = f"{_GRAPH}/v19.0/1234567890/messages"
		out = transport.api(self.name, "POST", url, data='{"to":"5215550001111"}')
		# The send path does response["messages"][0]["id"] with no guard.
		self.assertIn("messages", out)
		self.assertTrue(out["messages"][0]["id"].startswith(transport.DEMO_ID_PREFIX))
		self.assertEqual(out["contacts"][0]["wa_id"], "5215550001111")

	def test_demo_template_create_is_approved(self):
		"""A demo tenant must end up with usable templates: taller's _template_for() only picks APPROVED rows, so anything else leaves the demo unable to show the Recibido notification at all."""
		url = f"{_GRAPH}/v19.0/biz-1/message_templates"
		out = transport.api(self.name, "POST", url, data='{"category":"UTILITY"}')
		self.assertEqual(out["status"], "APPROVED")
		self.assertEqual(out["category"], "UTILITY")

	def test_demo_raw_duck_types_response(self):
		"""Call sites converted from requests.* use these four members."""
		r = transport.raw(self.name, "GET", f"{_GRAPH}/v19.0/biz-1/message_templates")
		self.assertEqual(r.status_code, 200)
		self.assertIsNone(r.raise_for_status())
		self.assertIsInstance(r.json(), dict)
		self.assertIsInstance(r.content, bytes)

	def test_demo_generic_get_has_media_keys(self):
		"""utils.webhook reads media_data["url"] unconditionally."""
		out = transport.api(self.name, "GET", f"{_GRAPH}/v19.0/some-media-id/")
		self.assertIn("url", out)
		self.assertIn("mime_type", out)




class TestLiveMode(unittest.TestCase):
	def setUp(self):
		frappe.set_user("Administrator")

	def tearDown(self):
		if frappe.db.exists("WhatsApp Account", _ACCOUNT):
			frappe.delete_doc("WhatsApp Account", _ACCOUNT, force=1, ignore_permissions=True)
		frappe.db.commit()

	def test_live_still_calls_through(self):
		name = _ensure_account(transport.MODE_LIVE)
		url = f"{_GRAPH}/v19.0/1234567890/messages"
		from frappe_whatsapp.frappe_whatsapp.tests.fakes import Response
		payload = {"messaging_product": "whatsapp", "contacts": [{"wa_id": "5215550001111"}], "messages": [{"id": "wamid.fictional-call-through"}]}
		with patch.object(transport.requests, "request", return_value=Response(payload=payload)) as mp:
			out = transport.api(name, "POST", url, data='{"messaging_product":"whatsapp","to":"5215550001111","type":"text","text":{"body":"Fictional call-through"}}')
		mp.assert_called_once()
		self.assertEqual(out["messages"], payload["messages"])

	def test_default_mode_is_live(self):
		"""Existing accounts predate the field."""
		name = _ensure_account(transport.MODE_LIVE)
		frappe.db.set_value("WhatsApp Account", name, "mode", None)
		frappe.clear_document_cache("WhatsApp Account", name)
		self.assertEqual(transport.mode_for(name), transport.MODE_LIVE)
		self.assertFalse(transport.is_demo(name))

	def test_live_without_token_fails_closed(self):
		"""Previously this fired the request and returned an opaque Meta 401."""
		name = _ensure_account(transport.MODE_LIVE, token=None)
		with patch.object(transport, "make_post_request") as mp:
			with self.assertRaises(frappe.ValidationError):
				transport.api(name, "POST", f"{_GRAPH}/v19.0/1234567890/messages", data="{}")
		mp.assert_not_called()




class TestDeliveryBridge(unittest.TestCase):
    def setUp(self):
        self.entry = {"id": "wamid.exact", "status": "delivered", "recipient_id": "5215550100999", "timestamp": "1788980400"}
        payload = canonical({"business_id": "990002", "change": {"field": "messages", "value": {
            "messaging_product": "whatsapp", "metadata": {"phone_number_id": "990001"}, "statuses": [self.entry]}}})
        self.receipt = frappe._dict(provider="WhatsApp", account_id="990001", app_id="990003", event_type="status",
            event_id=digest([self.entry["id"], self.entry["status"], self.entry["timestamp"]]), payload=payload,
            payload_hash=hashlib.sha256(payload.encode()).hexdigest(), state="Processing",
            attempts=1, lease_until=now_datetime() + timedelta(minutes=5))
        self.receipt.name = self.receipt.event_key = digest([self.receipt[k] for k in ("provider", "app_id", "account_id", "event_type", "event_id")])
        self.enterContext(patch.object(frappe, "request", None))
        self.enterContext(patch.object(frappe, "flags", frappe._dict(meta_webhook_receipt=self.receipt.name)))
        self.read = self.enterContext(patch.object(frappe.db, "get_value", return_value=self.receipt))
        self.apps = self.enterContext(patch.object(frappe, "get_installed_apps", return_value=["frappe", "crm", "frappe_whatsapp"]))
        self.exists = self.enterContext(patch.object(frappe.db, "exists", return_value=True))
        self.fold = self.enterContext(patch("crm.api.outbox_delivery.apply_delivery_receipt",
            return_value={"matched": True, "intent_name": "exact-intent", "intent_state": "Delivered", "reason_code": "native_delivery_applied"}))

    def call(self, entry=None, accounts=None):
        return delivery.fold_native_delivery(self.entry if entry is None else entry, ["exact-account"] if accounts is None else accounts)

    def test_actual_receipt_and_scope_are_passed_to_core_before_legacy_lookup(self):
        result = self.call()
        self.assertTrue(result["matched"])
        self.fold.assert_called_once_with(self.receipt.name, expected_entry=self.entry, account_records=("exact-account",))
        self.assertTrue(self.read.call_args.kwargs["for_update"])
        self.assertEqual(self.read.call_args.args[0], "Meta Webhook Receipt")

    def test_missing_target_does_not_claim_legacy_status_success(self):
        self.fold.return_value = {"matched": False, "reason_code": "native_delivery_target_missing"}
        self.assertEqual(self.call(), self.fold.return_value)

    def test_no_http_or_flag_only_authority(self):
        with patch.object(frappe, "request", object()), self.assertRaisesRegex(ReceiptError, "native_delivery_worker_required"):
            self.call()
        frappe.flags.meta_webhook_receipt = None
        with self.assertRaisesRegex(ReceiptError, "native_delivery_worker_required"):
            self.call()
        frappe.flags.meta_webhook_receipt = "forged"
        with self.assertRaises(ReceiptError):
            self.call()
        self.fold.assert_not_called()

    def test_changed_status_id_peer_or_timestamp_cannot_grant_missing_wm_success(self):
        for changes in ({"status": "read"}, {"id": "wamid.other"}, {"recipient_id": "5215550100000"}, {"timestamp": "1788980401"}):
            with self.assertRaises(ReceiptError):
                self.call(entry={**self.entry, **changes})
        self.fold.assert_not_called()

    def test_nonprocessing_wrong_event_and_tampered_receipt_are_denied(self):
        original = copy.deepcopy(self.receipt)
        for field, value in (("state", "Processed"), ("event_type", "message"), ("payload_hash", "0" * 64), ("event_key", "0" * 64)):
            self.receipt[field] = value
            with self.assertRaises(ReceiptError):
                self.call()
            self.receipt[field] = original[field]
        self.fold.assert_not_called()

    def test_ambiguous_account_list_never_reaches_core(self):
        for accounts in ([], ["one", "two"], "exact-account"):
            with self.assertRaises(ReceiptError):
                self.call(accounts=accounts)
        self.fold.assert_not_called()

    def test_processing_flag_without_live_attempt_cannot_grant_delivery(self):
        original = copy.deepcopy(self.receipt)
        for field, value in (("attempts", 0), ("attempts", True), ("lease_until", None), ("lease_until", "invalid"),
                             ("lease_until", now_datetime() - timedelta(seconds=1))):
            self.receipt[field] = value
            with self.assertRaisesRegex(ReceiptError, "native_delivery_claim_required"):
                self.call()
            self.receipt[field] = original[field]
        self.fold.assert_not_called()

    def test_absent_crm_or_native_schema_leaves_legacy_folding_available(self):
        self.apps.return_value = ["frappe", "frappe_whatsapp"]
        self.assertEqual(self.call(), {"matched": False, "reason_code": "native_delivery_schema_unavailable"})
        self.apps.return_value.append("crm")
        self.exists.return_value = False
        self.assertFalse(self.call()["matched"])
        self.fold.assert_not_called()

    def test_core_failure_propagates_without_commit_or_rollback(self):
        self.fold.side_effect = RuntimeError("fictional fold failure")
        with patch.object(frappe.db, "commit") as commit, patch.object(frappe.db, "rollback") as rollback:
            with self.assertRaises(RuntimeError):
                self.call()
            commit.assert_not_called()
            rollback.assert_not_called()




class TestLegacyTransport(unittest.TestCase):
    def setUp(self):
        self.account = frappe._dict(name="fictional-legacy-unit", phone_id="9941001", version="v23.0", mode="Live", status="Active")
        self.account.get_password = Mock(return_value="fictional-token")
        self.peer = "5215550194001"
        self.url = "https://graph.facebook.com/v23.0/9941001/messages"
        self.payload = {"messaging_product": "whatsapp", "to": self.peer, "type": "text", "text": {"body": "Fictional message"}}
        self.enterContext(patch.object(frappe, "flags", frappe._dict()))
        self.enterContext(patch.object(frappe, "get_installed_apps", return_value=[]))
        self.enterContext(patch.object(transport, "resolve_account", return_value=self.account))
        self.rows = self.enterContext(patch.object(frappe.db, "get_values", return_value=[self.account]))
        self.http = self.enterContext(patch.object(transport.requests, "request", side_effect=lambda *a, **k: self.response()))
        self.old_post = self.enterContext(patch.object(transport, "make_post_request"))
        self.old_request = self.enterContext(patch.object(transport, "make_request"))
        self.logs = self.enterContext(patch.object(frappe, "log_error"))

    def response(self, **kwargs):
        return Response(payload={"messaging_product": "whatsapp", "contacts": [{"wa_id": self.peer}],
                                 "messages": [{"id": "wamid.fictional-legacy"}]}, **kwargs)

    def call(self, entry="api", data=None, url=None, **kwargs):
        data = json.dumps(self.payload) if data is None else data
        url = url or self.url
        if entry == "post":
            return transport.post(self.account, url, data=data, **kwargs)
        return getattr(transport, entry)(self.account, "POST", url, data=data, **kwargs)

    def test_api_raw_and_post_use_frozen_bounded_physical_http_not_old_helpers(self):
        for entry in ("api", "raw", "post"):
            self.call(entry)
            args, kwargs = self.http.call_args
            self.assertEqual(args, ("POST", self.url))
            self.assertEqual(json.loads(kwargs["data"]), self.payload)
            self.assertIsInstance(kwargs["data"], bytes)
            self.assertFalse(kwargs["allow_redirects"])
            self.assertEqual(kwargs["timeout"], (5, 20))
            self.assertTrue(kwargs["stream"])
            self.assertEqual(kwargs["headers"]["Content-Type"], "application/json")
        self.assertEqual(self.http.call_count, 3)
        self.old_post.assert_not_called()
        self.old_request.assert_not_called()

    def test_a_delivered_send_to_the_short_mobile_spelling_is_success_not_a_failure(self):
        sent = "52" + self.peer[3:]
        self.http.side_effect = lambda *a, **k: Response(payload={"messaging_product": "whatsapp",
            "contacts": [{"input": sent, "wa_id": self.peer}], "messages": [{"id": "wamid.fictional-short-spelling"}]})
        result = self.call(data=json.dumps({**self.payload, "to": sent}))
        self.assertEqual(result["messages"][0]["id"], "wamid.fictional-short-spelling")

    def test_optional_crm_absent_still_validates_current_account_without_creating(self):
        with patch.object(frappe, "get_doc", side_effect=AssertionError("No identity creation")):
            self.call()
        self.assertTrue(self.rows.call_args.kwargs["for_update"])
        self.assertEqual(self.rows.call_args.args[1], {"phone_id": self.account.phone_id})

    def test_installed_but_broken_crm_cannot_silently_fall_through(self):
        with patch.object(frappe, "get_installed_apps", return_value=["crm"]), patch.dict(sys.modules, {"crm.api.outbox_legacy": None}):
            with self.assertRaisesRegex(adapter.LegacySendBlocked, "legacy_control_unavailable"):
                self.call()
        self.http.assert_not_called()

    def test_current_read_conflict_code_survives_adapter_without_http(self):
        from crm.api.outbox_legacy import LegacySendBlocked
        with patch.object(frappe, "get_installed_apps", return_value=["crm"]), \
                patch("crm.api.outbox_legacy.guard_legacy_send", side_effect=LegacySendBlocked("legacy_control_conflict")):
            with self.assertRaisesRegex(adapter.LegacySendBlocked, "^legacy_control_conflict$"):
                self.call()
        self.http.assert_not_called()

    def test_wrong_missing_duplicate_inactive_and_demo_current_accounts_hold(self):
        original = copy.copy(self.account)
        for rows in ([], [original, original], [frappe._dict(original, name="other")],
                     [frappe._dict(original, status="Inactive")], [frappe._dict(original, mode="Demo")],
                     [frappe._dict(original, version="v24.0")]):
            self.rows.return_value = rows
            with self.assertRaisesRegex(adapter.LegacySendBlocked, "legacy_account_scope_invalid"):
                self.call()
        self.http.assert_not_called()

    def test_unsafe_or_ambiguous_urls_are_rejected_before_account_lookup(self):
        for url in (self.url.replace("https:", "http:"), self.url.replace("graph.facebook.com", "evil.invalid"),
                    self.url.replace("graph.facebook.com", "user@graph.facebook.com"),
                    self.url.replace("graph.facebook.com", "graph.facebook.com:444"), self.url + "/", self.url + "?access_token=secret",
                    self.url + "#fragment", self.url.replace("messages", "%6dessages"), self.url.replace("messages", "messages/extra")):
            with self.subTest(url=url), self.assertRaises(adapter.LegacySendBlocked):
                self.call(url=url)
        self.rows.assert_not_called()
        self.http.assert_not_called()

    def test_duplicate_keys_multibody_form_and_batch_overrides_are_rejected(self):
        for data in ('{"to":"1","to":"2"}', '{"text":{"body":"a","body":"b"}}', '[]',
                     'to=5215550194001&type=text', '{"batch":[{"method":"POST"}]}'):
            with self.assertRaises(adapter.LegacySendBlocked):
                self.call(data=data)
        for data in ('{"batch":[]}', 'batch=%5B%5D', 'method=POST&to=1'):
            with self.assertRaises(adapter.LegacySendBlocked):
                self.call(data=data, url="https://graph.facebook.com/v23.0")
        for kwargs in ({"json": self.payload}, {"params": {"to": "different"}}, {"files": {"file": b"no"}}):
            with self.assertRaises(adapter.LegacySendBlocked):
                self.call("raw", **kwargs)
        self.http.assert_not_called()

    def test_invalid_and_multiple_recipients_cannot_choose_a_different_scope(self):
        for extra in ({"to": "+" + self.peer}, {"to": [self.peer]}, {"to": 123}, {"recipient": {"id": self.peer}},
                      {"messaging_product": "messenger"}, {"recipient_type": "group"}, {"image": {"id": "extra"}}, {"type": []}):
            with self.assertRaises(adapter.LegacySendBlocked):
                self.call(data=json.dumps({**self.payload, **extra}))
        self.http.assert_not_called()

    def test_oversize_and_opaque_batch_bodies_cannot_hide_as_administrative_calls(self):
        from io import BytesIO
        root = "https://graph.facebook.com/v23.0"
        for body in ('{"batch":[' + ' ' * 65536 + '] }', 'batch=' + 'x' * 65536,
                     [("batch", "[]")], BytesIO(b"batch=[]"), {b"batch": "[]"}, '[{"method":"POST"}]'):
            with self.subTest(kind=type(body).__name__), self.assertRaises(adapter.LegacySendBlocked):
                self.call("raw", data=body, url=root)
        with self.assertRaises(adapter.LegacySendBlocked):
            transport.raw(self.account, "POST", root, files={"batch": (None, "[]")})
        for kwargs in ({"params": {b"batch": "[]"}}, {"params": {"batch[0][method]": "POST"}},
                       {"data": {"batch[0][method]": "POST"}}):
            with self.assertRaises(adapter.LegacySendBlocked):
                transport.raw(self.account, "POST", root, **kwargs)
        self.http.assert_not_called()
        self.old_post.assert_not_called()

    def test_raw_json_is_frozen_and_redirect_timeout_overrides_cannot_relax_bounds(self):
        transport.raw(self.account, "POST", self.url, json=self.payload, allow_redirects=True, timeout=None)
        kwargs = self.http.call_args.kwargs
        self.assertNotIn("json", kwargs)
        self.payload["text"]["body"] = "Changed after attempt"
        self.assertEqual(json.loads(kwargs["data"])["text"]["body"], "Fictional message")
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(kwargs["timeout"], (5, 20))

    def test_read_and_presence_actions_are_honestly_held_without_recipient_guess(self):
        for body in ({"messaging_product": "whatsapp", "status": "read", "message_id": "wamid.private"},
                     {"recipient": {"id": self.peer}, "sender_action": "mark_seen"}):
            with self.assertRaisesRegex(adapter.LegacySendBlocked, "legacy_action_recipient_unverified"):
                self.call(data=json.dumps(body))
        self.http.assert_not_called()

    def test_admin_media_upload_and_get_keep_existing_transport_paths(self):
        url = "https://graph.facebook.com/v23.0/9941001/message_templates"
        self.call(data='{"name":"approved_template"}', url=url)
        self.old_post.assert_called_once()
        transport.raw(self.account, "POST", url.replace("message_templates", "media"),
            data={"messaging_product": "whatsapp"}, files={"file": b"fictional"})
        transport.raw(None, "GET", "https://lookaside.fbsbx.com/media")
        self.assertEqual(self.http.call_count, 2)
        self.rows.assert_not_called()

    def test_demo_stays_no_effect_and_does_not_invent_live_native_acceptance(self):
        self.account.mode = "Demo"
        with patch.object(transport, "_log_demo"):
            out = self.call(data='{}')
        self.assertTrue(out["messages"][0]["id"].startswith(transport.DEMO_ID_PREFIX))
        self.rows.assert_not_called()
        self.http.assert_not_called()

    def test_request_body_depth_size_cycles_and_nonfinite_numbers_hold(self):
        nested = {}
        for _ in range(14):
            nested = {"x": nested}
        cyclic = {}; cyclic["x"] = cyclic
        for body in ({**self.payload, "text": {"body": "x" * 65536}},
                     {**self.payload, "text": nested}, {**self.payload, "text": cyclic},
                     {**self.payload, "text": {"body": float("nan")}}):
            with self.assertRaises(adapter.LegacySendBlocked):
                with adapter.guard_transport_send(self.account, "POST", self.url, json_body=body):
                    self.fail("invalid bounded body")
        self.http.assert_not_called()

    def test_method_override_headers_hold_before_http(self):
        with self.assertRaises(adapter.LegacySendBlocked):
            self.call(headers={"X-HTTP-Method-Override": "DELETE"})
        self.http.assert_not_called()

    def test_pre_http_hold_replaces_stale_integration_response_with_static_error(self):
        frappe.flags.integration_request = Mock()
        frappe.flags.integration_request.json.return_value = {"error": {"message": "prior private token"}}
        with self.assertRaises(adapter.LegacySendBlocked):
            self.call(data="{}")
        self.assertEqual(frappe.flags.integration_request.json(), {"error": {"message": "legacy_message_scope_invalid"}})
        self.http.assert_not_called()

    def test_redirect_timeout_oversize_malformed_wrong_recipient_are_safe_unknown(self):
        cases = [Response(status=302), TimeoutError("token/body/private URL"),
                 Response(chunks=[b"x" * 65537]), Response(chunks=[b"not-json"]),
                 Response(payload={"messages": [{"id": "wamid.fake"}], "contacts": [{"wa_id": "other"}]}),
                 Response(chunks=[b' {"messages":[],"messages":[]}'])]
        for value in cases:
            self.http.side_effect = value if isinstance(value, Exception) else None
            self.http.return_value = value
            with self.assertRaises(adapter.LegacyMessageError) as error:
                self.call()
            self.assertEqual((error.exception.reason_code, error.exception.outcome), ("provider_response_uncertain", "Unknown"))
            self.assertEqual(frappe.flags.integration_request.json(), {"error": {"message": "provider_response_uncertain"}})
            if not isinstance(value, Exception):
                self.assertTrue(value.closed)
        self.logs.assert_not_called()

    def test_explicit_graph_4xx_exposes_static_failure_only(self):
        self.http.side_effect = None
        self.http.return_value = Response(status=400, payload={"error": {"code": 190, "message": "private token and raw body"}})
        with self.assertRaises(adapter.LegacyMessageError) as error:
            self.call()
        self.assertEqual((error.exception.reason_code, error.exception.outcome), ("provider_rejected", "Failed"))
        self.assertNotIn("private", json.dumps(frappe.flags.integration_request.json()))
        self.logs.assert_not_called()

    def test_response_deadline_is_checked_while_streaming(self):
        self.http.side_effect = None
        self.http.return_value = self.response()
        with patch("frappe_whatsapp.native_outbox.time.monotonic", side_effect=[0, 31]):
            with self.assertRaisesRegex(adapter.LegacyMessageError, "provider_response_uncertain"):
                self.call()




from crm.tests.test_outbox import LegacyGuardFixture




class TestLegacyTransportSql(LegacyGuardFixture):
    def setUp(self):
        # The fixture rolls back to its savepoint, so hooks its work queued (outbox
        # and receipt enqueues) must not fire at a later test's real commit.
        self.callbacks = list(frappe.db.after_commit._functions)
        self.addCleanup(self.restore_callbacks)
        super().setUp()

    def restore_callbacks(self):
        frappe.db.after_commit._functions.clear()
        frappe.db.after_commit._functions.extend(self.callbacks)

    def test_both_entry_points_and_post_deny_actual_control_before_http(self):
        self.open()
        with patch.object(transport.requests, "request") as http, patch.object(transport, "make_post_request") as old:
            for method in ("api", "raw", "post"):
                args = (self.account, "https://graph.facebook.com/v23.0/" + self.account_id + "/messages")
                if method != "post":
                    args = (args[0], "POST", args[1])
                with self.assertRaisesRegex(adapter.LegacySendBlocked, "native_outbound_intent_required"):
                    getattr(transport, method)(*args, data=json.dumps(self.payload))
            http.assert_not_called()
            old.assert_not_called()

    def test_native_worker_real_gateway_and_guard_reach_one_double_under_same_fence(self):
        from crm.api import outbox, conversations as control
        name = self.native_intent()
        def provider(method, url, **kwargs):
            control._assert_fence(self.name)
            intent = outbox._load(name)
            self.assertEqual(intent.state, "Submitting")
            self.assertEqual(kwargs["data"], intent.payload.encode())
            return Response(payload={"messaging_product": "whatsapp", "contacts": [{"wa_id": self.peer}],
                                     "messages": [{"id": "wamid.native-through-legacy-guard"}]})
        # dispatch_intent owns its transaction and commits at each state change. A
        # real commit ends the fixture's transaction: its savepoint is gone (MySQL
        # 1305 on cleanup) and its rows persist. The fence is a lock, not a commit.
        with patch.object(frappe.db, "rollback"), patch.object(frappe.db, "commit"), \
                patch.object(transport.requests, "request", side_effect=provider) as http:
            outbox.dispatch_intent(name)
        self.assertEqual(outbox._load(name).state, "Accepted")
        self.assertEqual(http.call_count, 1)

    def test_private_staff_and_uncontrolled_customer_use_real_guard_without_rows(self):
        from crm.api import conversations as control
        self.private_identity()
        def provider(*args, **kwargs):
            peer = json.loads(kwargs["data"])["to"]
            key = control.conversation_key("WhatsApp", self.account_id, peer)
            control._assert_fence(key)
            self.assertFalse(frappe.db.get_value(control.DOCTYPE, key, "name", for_update=True))
            return Response(payload={"messaging_product": "whatsapp", "contacts": [{"wa_id": peer}], "messages": [{"id": "wamid.legacy-staff-route"}]})
        with patch.object(transport.requests, "request", side_effect=provider) as http:
            for peer in (self.peer, self.peer + "1"):
                transport.api(self.account, "POST", "https://graph.facebook.com/v23.0/" + self.account_id + "/messages",
                              data=json.dumps({**self.payload, "to": peer}))
        self.assertEqual(http.call_count, 2)




class TestWhatsAppNotification(IntegrationTestCase):
    """Tests for WhatsApp Notification doctype."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._ensure_test_account()
        cls._ensure_test_template()

    @classmethod
    def _ensure_test_account(cls):
        if not frappe.db.exists("WhatsApp Account", "Test WA Notif Account"):
            account = frappe.get_doc({
                "doctype": "WhatsApp Account",
                "token": "test-token",
                "account_name": "Test WA Notif Account",
                "status": "Active",
                "url": "https://graph.facebook.com",
                "version": "v17.0",
                "phone_id": PHONE_ID__whatsapp_notification,
                "business_id": "notif_test_business_id",
                "app_id": "notif_test_app_id",
                "webhook_verify_token": "notif_test_verify_token",
                "is_default_incoming": 1,
                "is_default_outgoing": 1,
            })
            account.insert(ignore_permissions=True)
            frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

    @classmethod
    def _ensure_test_template(cls):
        template_name = "test_notif_template-en"
        if not frappe.db.exists("WhatsApp Templates", template_name):
            doc = frappe.get_doc({
                "doctype": "WhatsApp Templates",
                "template_name": "test_notif_template",
                "actual_name": "test_notif_template",
                "template": "Hello {{1}}, your order {{2}} is ready",
                "sample_values": "John,ORD-001",
                "category": "TRANSACTIONAL",
                "language": frappe.db.get_value("Language", {"language_code": "en"}) or "en",
                "language_code": "en",
                "whatsapp_account": "Test WA Notif Account",
                "status": "APPROVED",
                "id": "test_notif_template_id",
                "header_type": "",
            })
            doc.db_insert()
            frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

    def setUp(self):
        # Set password within each test's transaction scope
        from frappe.utils.password import set_encrypted_password
        set_encrypted_password("WhatsApp Account", "Test WA Notif Account", "test_notif_token", "token")
        make_default_account("Test WA Notif Account")
        # Message sends leave through the fence's own requests.request
        # (transport._message_api), not make_post_request. Double that physical
        # boundary for every test so nothing can reach Meta.
        self.wamid = "wamid.notif_unused"
        self.http = self.enterContext(patch.object(transport.requests, "request", side_effect=self._graph))
        self.old_post = self.enterContext(patch.object(transport, "make_post_request"))

    def _graph(self, method, url, **kwargs):
        """Graph accepting the send for the exact recipient it was given."""
        to = json.loads(kwargs["data"])["to"]
        return Response(payload={"messaging_product": "whatsapp", "contacts": [{"input": to, "wa_id": to}],
                                 "messages": [{"id": self.wamid}]})

    def _sent(self):
        """Body of the single message POST that reached the physical boundary."""
        self.http.assert_called_once()
        self.old_post.assert_not_called()
        args, kwargs = self.http.call_args
        self.assertEqual(args, ("POST", MESSAGES_URL__whatsapp_notification))
        return json.loads(kwargs["data"])

    def tearDown(self):
        for name in frappe.get_all("WhatsApp Notification", filters={"notification_name": ["like", "Test Notif%"]}, pluck="name"):
            frappe.delete_doc("WhatsApp Notification", name, force=True)
        frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

    def _make_notification(self, **kwargs):
        doc = frappe.get_doc({
            "doctype": "WhatsApp Notification",
            "notification_name": kwargs.get("notification_name", "Test Notif 1"),
            "notification_type": kwargs.get("notification_type", "DocType Event"),
            "reference_doctype": kwargs.get("reference_doctype", "User"),
            "field_name": kwargs.get("field_name", "mobile_no"),
            "doctype_event": kwargs.get("doctype_event", "After Save"),
            "template": kwargs.get("template", "test_notif_template-en"),
            "disabled": kwargs.get("disabled", 0),
            "condition": kwargs.get("condition", ""),
        })
        if kwargs.get("fields"):
            for f in kwargs["fields"]:
                doc.append("fields", {"field_name": f})
        doc.insert(ignore_permissions=True)
        return doc

    def test_notification_creation(self):
        """Test basic notification creation."""
        doc = self._make_notification()
        self.assertTrue(frappe.db.exists("WhatsApp Notification", doc.name))

    def test_notification_autoname(self):
        """Test notification is named from notification_name field."""
        doc = self._make_notification(notification_name="Test Notif Autoname")
        self.assertEqual(doc.name, "Test Notif Autoname")

    def test_validate_invalid_field_name(self):
        """Test validation fails for non-existent field name."""
        with self.assertRaises(frappe.ValidationError):
            self._make_notification(
                notification_name="Test Notif BadField",
                field_name="nonexistent_field_xyz"
            )

    def test_validate_valid_field_name(self):
        """Test validation passes for existing field name."""
        doc = self._make_notification(
            notification_name="Test Notif GoodField",
            field_name="email"
        )
        self.assertIsNotNone(doc.name)

    def test_validate_custom_attachment_requires_attach(self):
        """Test that custom_attachment requires either attach or attach_from_field."""
        with self.assertRaises(frappe.ValidationError):
            doc = frappe.get_doc({
                "doctype": "WhatsApp Notification",
                "notification_name": "Test Notif NoAttach",
                "notification_type": "DocType Event",
                "reference_doctype": "User",
                "field_name": "mobile_no",
                "doctype_event": "After Save",
                "template": "test_notif_template-en",
                "custom_attachment": 1,
                "attach": "",
                "attach_from_field": "",
            })
            doc.insert(ignore_permissions=True)

    def test_validate_set_property_after_alert_field_exists(self):
        """Test set_property_after_alert references existing field."""
        with self.assertRaises(frappe.ValidationError):
            doc = frappe.get_doc({
                "doctype": "WhatsApp Notification",
                "notification_name": "Test Notif BadProp",
                "notification_type": "DocType Event",
                "reference_doctype": "User",
                "field_name": "mobile_no",
                "doctype_event": "After Save",
                "template": "test_notif_template-en",
                "set_property_after_alert": "nonexistent_field_abc",
            })
            doc.insert(ignore_permissions=True)

    def test_format_number(self):
        """Test format_number strips leading +."""
        doc = self._make_notification(notification_name="Test Notif Format")
        self.assertEqual(doc.format_number("+919900112233"), "919900112233")
        self.assertEqual(doc.format_number("919900112233"), "919900112233")

    def test_on_trash_clears_cache(self):
        """Test on_trash clears the notification map cache."""
        doc = self._make_notification(notification_name="Test Notif Cache")
        frappe.cache().set_value("whatsapp_notification_map", {"test": True})

        # Call on_trash directly to avoid side effects from doc.delete()
        # (delete triggers run_server_script_for_doc_event which rebuilds cache)
        doc.on_trash()

        cached = frappe.cache().get_value("whatsapp_notification_map")
        self.assertFalse(cached)

    def test_send_template_message(self):
        """Test send_template_message sends correct data."""
        # The fence sets integration_request itself, which notify() reads.
        self.wamid = "wamid.notif_test_1"

        doc = self._make_notification(
            notification_name="Test Notif Send",
            field_name="mobile_no",
            fields=["first_name", "name"],
        )

        # Create a mock source document
        user = frappe.get_doc("User", "Administrator")
        user.mobile_no = "919900112233"

        doc.send_template_message(user)

        sent_data = self._sent()
        self.assertEqual(sent_data["messaging_product"], "whatsapp")
        self.assertEqual(sent_data["to"], "919900112233")
        self.assertEqual(sent_data["type"], "template")
        self.assertEqual(sent_data["template"]["name"], "test_notif_template")

    def _last_log(self):
        return json.loads(frappe.get_last_doc("WhatsApp Notification Log", filters={"template": "test_notif_template-en"}).meta_data)

    def test_send_template_message_logs_metas_reply(self):
        self.wamid = "wamid.notif_log_1"
        doc = self._make_notification(notification_name="Test Notif Log", field_name="mobile_no")
        user = frappe.get_doc("User", "Administrator")
        user.mobile_no = "919900112233"
        doc.send_template_message(user)
        self.assertEqual(self._last_log()["messages"], [{"id": "wamid.notif_log_1"}])

    def test_send_template_message_logs_a_demo_send(self):
        doc = self._make_notification(notification_name="Test Notif Demo Log", field_name="mobile_no")
        user = frappe.get_doc("User", "Administrator")
        user.mobile_no = "919900112233"
        frappe.flags.integration_request = None
        with patch.object(transport, "is_demo", return_value=True):
            doc.send_template_message(user)
        self.http.assert_not_called()
        self.assertTrue(self._last_log()["messages"][0]["id"].startswith(transport.DEMO_ID_PREFIX))

    def test_send_template_message_with_condition(self):
        """Test that condition evaluation works."""
        self.wamid = "wamid.notif_cond_1"

        doc = self._make_notification(
            notification_name="Test Notif Condition",
            field_name="mobile_no",
            condition="doc.enabled == 1",
        )

        # User with enabled=1 should trigger
        user = frappe.get_doc("User", "Administrator")
        user.mobile_no = "919900112299"
        user.enabled = 1
        doc.send_template_message(user)
        self.assertEqual(self._sent()["to"], "919900112299")

    def test_send_template_message_condition_not_met(self):
        """Test that message is not sent when condition is not met."""
        doc = self._make_notification(
            notification_name="Test Notif NoSend",
            field_name="mobile_no",
            condition="doc.enabled == 0",
        )

        user = frappe.get_doc("User", "Administrator")
        user.mobile_no = "919900112299"
        user.enabled = 1
        doc.send_template_message(user)

        self.assertFalse(self.http.called)
        self.assertFalse(self.old_post.called)

    def test_disabled_notification_does_not_send(self):
        """Test that disabled notification does not trigger."""
        doc = self._make_notification(
            notification_name="Test Notif Disabled",
            disabled=1,
        )
        user = frappe.get_doc("User", "Administrator")
        user.mobile_no = "919900112299"

        # Should return early without sending
        result = doc.send_template_message(user)
        self.assertIsNone(result)

    def test_opening_sales_invoice_sends_no_whatsapp_notification(self):
        """Opening Sales Invoices send nothing on submit or scheduled runs; 'No' and Purchase Invoices still send."""
        self.wamid = "wamid.notif_opening_1"
        notif = self._make_notification(
            notification_name="Test Notif Opening SI",
            reference_doctype="Sales Invoice",
            field_name="contact_mobile",
            doctype_event="After Submit",
        )
        opening_si = frappe.new_doc("Sales Invoice")
        opening_si.name = "SINV-OPEN-WA-1"
        opening_si.contact_mobile = "919900112233"
        opening_si.is_opening = "Yes"
        notif.send_template_message(opening_si)
        self.assertFalse(self.http.called)

        for value in ("No", ""):
            self.http.reset_mock()
            normal_si = frappe.new_doc("Sales Invoice")
            normal_si.name = f"SINV-NORM-WA-{value or 'blank'}"
            normal_si.contact_mobile = "919900112233"
            normal_si.is_opening = value
            notif.send_template_message(normal_si)
            self.assertEqual(self._sent()["to"], "919900112233")

        # Purchase Invoices keep their notifications even when marked as opening.
        self.http.reset_mock()
        pi_notif = self._make_notification(
            notification_name="Test Notif Opening PI",
            reference_doctype="Purchase Invoice",
            field_name="contact_mobile",
            doctype_event="After Submit",
        )
        opening_pi = frappe.new_doc("Purchase Invoice")
        opening_pi.name = "PINV-OPEN-WA-1"
        opening_pi.contact_mobile = "919900112244"
        opening_pi.is_opening = "Yes"
        pi_notif.send_template_message(opening_pi)
        self.assertEqual(self._sent()["to"], "919900112244")

        # Days After path reads documents from the database and calls send_template_message.
        self.http.reset_mock()
        days_notif = self._make_notification(
            notification_name="Test Notif Opening Days After",
            reference_doctype="Sales Invoice",
            field_name="contact_mobile",
            doctype_event="Days After",
        )
        days_notif.date_changed = "due_date"
        days_notif.days_in_advance = 1
        docs_by_name = {
            "SINV-DAY-OPEN": opening_si,
            "SINV-DAY-NORM": normal_si,
        }
        normal_si.is_opening = "No"
        normal_si.contact_mobile = "919900112255"
        real_get_all = frappe.get_all
        real_get_doc = frappe.get_doc
        with (
            patch.object(
                frappe,
                "get_all",
                side_effect=lambda *a, **kw: [
                    frappe._dict(name="SINV-DAY-OPEN"),
                    frappe._dict(name="SINV-DAY-NORM"),
                ]
                if a and a[0] == "Sales Invoice"
                else real_get_all(*a, **kw),
            ),
            patch.object(
                frappe,
                "get_doc",
                side_effect=lambda *a, **kw: docs_by_name[a[1]]
                if len(a) >= 2 and a[0] == "Sales Invoice" and a[1] in docs_by_name
                else real_get_doc(*a, **kw),
            ),
        ):
            days_notif.get_documents_for_today()
        self.assertEqual(self.http.call_count, 1)
        self.assertEqual(self._sent()["to"], "919900112255")

    def test_scheduler_event_notification(self):
        """Test creating a scheduler event notification."""
        doc = frappe.get_doc({
            "doctype": "WhatsApp Notification",
            "notification_name": "Test Notif Scheduler",
            "notification_type": "Scheduler Event",
            "reference_doctype": "User",
            "event_frequency": "Daily",
            "template": "test_notif_template-en",
            "condition": "",
        })
        doc.insert(ignore_permissions=True)
        self.assertEqual(doc.notification_type, "Scheduler Event")
        self.assertEqual(doc.event_frequency, "Daily")




class TestWhatsAppNotificationLog(IntegrationTestCase):
    """Tests for WhatsApp Notification Log doctype."""

    def tearDown(self):
        for name in frappe.get_all("WhatsApp Notification Log", filters={"template": ["like", "Test Log%"]}, pluck="name"):
            frappe.delete_doc("WhatsApp Notification Log", name, force=True)
        frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

    def test_log_creation(self):
        """Test basic notification log creation."""
        doc = frappe.get_doc({
            "doctype": "WhatsApp Notification Log",
            "template": "Test Log Template",
            "meta_data": '{"status": "success"}'
        })
        doc.insert(ignore_permissions=True)
        self.assertTrue(frappe.db.exists("WhatsApp Notification Log", doc.name))

    def test_log_with_json_metadata(self):
        """Test log stores JSON metadata correctly."""
        import json
        meta = {"messages": [{"id": "wamid.123"}], "contacts": [{"wa_id": "919900112233"}]}
        doc = frappe.get_doc({
            "doctype": "WhatsApp Notification Log",
            "template": "Test Log JSON",
            "meta_data": json.dumps(meta)
        })
        doc.insert(ignore_permissions=True)
        doc.reload()

        stored_meta = json.loads(doc.meta_data)
        self.assertEqual(stored_meta["messages"][0]["id"], "wamid.123")

    def test_log_with_error_metadata(self):
        """Test log stores error metadata."""
        import json
        meta = {"error": "Failed to send message: Invalid phone number"}
        doc = frappe.get_doc({
            "doctype": "WhatsApp Notification Log",
            "template": "Test Log Error",
            "meta_data": json.dumps(meta)
        })
        doc.insert(ignore_permissions=True)
        doc.reload()

        stored_meta = json.loads(doc.meta_data)
        self.assertIn("error", stored_meta)




# DOCO FORK HUNK: G7 retention. Upstream ships no clear_old_logs on this
# controller, so the table grew forever — one row per template send AND one per
# inbound webhook event. Appended here rather than in a new file to keep the
# fork's divergence from upstream in as few places as possible.
class TestWhatsAppNotificationLogRetention(IntegrationTestCase):
    """The Log Settings contract + the purge window."""

    DEFAULT_DAYS = 90
    PREFIX = "g7ret-wnl-"
    TABLE = "tabWhatsApp Notification Log"

    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")
        self._wipe()

    def tearDown(self):
        self._wipe()
        # NOTE: no commit here. The sibling TestWhatsAppNotificationLog commits
        # its cleanup because its fixtures are committed; these are not.
        super().tearDown()

    def _wipe(self):
        frappe.db.sql(
            f"DELETE FROM `{self.TABLE}` WHERE name LIKE %s", (self.PREFIX + "%",)
        )

    def _row(self, suffix, age_days, age_hours=0):
        """Insert a fixture row aged on THE SITE'S CLOCK."""
        name = self.PREFIX + suffix
        created = add_to_date(now_datetime(), days=-age_days, hours=-age_hours)
        frappe.db.sql(
            f"""INSERT INTO `{self.TABLE}`
                (name, creation, modified, owner, modified_by, docstatus)
                VALUES (%s, %s, %s, 'Administrator', 'Administrator', 0)""",
            (name, created, now_datetime()),
        )
        return name

    def _surviving(self):
        return {
            r[0]
            for r in frappe.db.sql(
                f"SELECT name FROM `{self.TABLE}` WHERE name LIKE %s",
                (self.PREFIX + "%",),
            )
        }

    def _clear(self, days=None):
        from frappe.model.base_document import get_controller

        controller = get_controller("WhatsApp Notification Log")
        with patch.object(frappe.db, "commit"):
            if days is None:
                controller.clear_old_logs()
            else:
                controller.clear_old_logs(days)

    def _clear_count(self, days=None):
        """_clear, but hand back what clear_old_logs returned."""
        from frappe.model.base_document import get_controller

        controller = get_controller("WhatsApp Notification Log")
        with patch.object(frappe.db, "commit"):
            if days is None:
                return controller.clear_old_logs()
            return controller.clear_old_logs(days)

    def test_the_window_edge_is_measured_in_hours_on_the_site_clock(self):
        """The LAST DAY of the window — what two different clocks got wrong."""
        just_inside = self._row("edge_inside", self.DEFAULT_DAYS, age_hours=-1)  # days - 1 h
        just_outside = self._row("edge_outside", self.DEFAULT_DAYS, age_hours=1)  # days + 1 h
        self._clear(self.DEFAULT_DAYS)
        survivors = self._surviving()
        self.assertIn(just_inside, survivors, "one hour INSIDE the window must survive")
        self.assertNotIn(just_outside, survivors, "one hour PAST the window must go")

    def test_the_purge_returns_its_count_as_data(self):
        """A purge summary must be reachable without scraping stdout: `frappe.logger(...).info(...)` writes NOTHING on the lab, on cell-0 or on the boat site (frappe's default level is WARNING only when _dev_server is set, ERROR otherwise, and DEV_SERVER is unset)."""
        self.assertEqual(self._clear_count(self.DEFAULT_DAYS), 0)
        self._row("old_a", self.DEFAULT_DAYS + 40)
        self._row("old_b", self.DEFAULT_DAYS + 41)
        self._row("fresh", 1)
        self.assertEqual(self._clear_count(self.DEFAULT_DAYS), 2)
        self.assertEqual(self._clear_count(self.DEFAULT_DAYS), 0, "idempotent")
        self.assertEqual(self._clear_count(0), 0, "disabled returns 0, not None")

    def test_log_settings_accepts_this_doctype(self):
        """Log Settings validates every logs_to_clear row against its LogType protocol and SILENTLY DELETES the ones that fail — so without clear_old_logs, boat's LOG_RETENTION entry would register nothing."""
        from frappe.core.doctype.log_settings.log_settings import _supports_log_clearing

        _supports_log_clearing.clear_cache()  # @site_cache memoises per process
        self.assertTrue(_supports_log_clearing("WhatsApp Notification Log"))

    def test_rows_past_the_window_go_and_recent_rows_stay(self):
        old = self._row("old", self.DEFAULT_DAYS + 40)
        edge = self._row("edge", self.DEFAULT_DAYS + 1)
        fresh = self._row("fresh", 1)
        inside = self._row("inside", self.DEFAULT_DAYS - 10)
        self.assertEqual(self._surviving(), {old, edge, fresh, inside})
        self._clear(self.DEFAULT_DAYS)
        self.assertEqual(self._surviving(), {fresh, inside})

    def test_default_window_is_used_when_days_is_unset(self):
        self._row("old", self.DEFAULT_DAYS + 40)
        fresh = self._row("fresh", 1)
        self._clear()
        self.assertEqual(self._surviving(), {fresh})

    def test_zero_or_negative_days_disables_the_purge(self):
        old = self._row("old", self.DEFAULT_DAYS + 400)
        fresh = self._row("fresh", 1)
        self._clear(0)
        self.assertEqual(self._surviving(), {old, fresh})
        self._clear(-7)
        self.assertEqual(self._surviving(), {old, fresh})

    def test_second_run_is_idempotent(self):
        self._row("old", self.DEFAULT_DAYS + 40)
        fresh = self._row("fresh", 1)
        self._clear(self.DEFAULT_DAYS)
        self.assertEqual(self._surviving(), {fresh})
        self._clear(self.DEFAULT_DAYS)
        self.assertEqual(self._surviving(), {fresh})

    def test_batching_clears_more_rows_than_one_batch(self):
        from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_notification_log import (
            whatsapp_notification_log as mod,
        )

        names = {self._row(f"bulk{i}", self.DEFAULT_DAYS + 30) for i in range(7)}
        fresh = self._row("fresh", 1)
        with patch.object(mod, "DELETE_BATCH", 3):
            self._clear(self.DEFAULT_DAYS)
        self.assertEqual(self._surviving(), {fresh})
        for name in names:
            self.assertFalse(
                frappe.db.exists("WhatsApp Notification Log", name)
            )




class TestFormatNumber(IntegrationTestCase):
    """Tests for format_number utility."""

    def test_strips_leading_plus(self):
        self.assertEqual(format_number("+919900112233"), "919900112233")

    def test_no_plus_unchanged(self):
        self.assertEqual(format_number("919900112233"), "919900112233")

    def test_plus_only_at_start(self):
        self.assertEqual(format_number("+1234567890"), "1234567890")




class TestGetWhatsAppAccount(IntegrationTestCase):
    """Tests for get_whatsapp_account utility."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._ensure_test_accounts()

    @classmethod
    def _ensure_test_accounts(cls):
        if not frappe.db.exists("WhatsApp Account", "Test Utils Account"):
            account = frappe.get_doc({
                "doctype": "WhatsApp Account",
                "token": "test-token",
                "account_name": "Test Utils Account",
                "status": "Active",
                "url": "https://graph.facebook.com",
                "version": "v17.0",
                "phone_id": "utils_test_phone_id",
                "business_id": "utils_test_business_id",
                "app_id": "utils_test_app_id",
                "webhook_verify_token": "utils_test_verify_token",
                "is_default_incoming": 1,
                "is_default_outgoing": 1,
            })
            account.insert(ignore_permissions=True)
            frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

    def setUp(self):
        make_default_account("Test Utils Account")

    def test_get_account_by_phone_id(self):
        """Test getting account by phone_id."""
        account = get_whatsapp_account(phone_id="utils_test_phone_id")
        self.assertIsNotNone(account)
        self.assertEqual(account.name, "Test Utils Account")

    def test_get_account_by_phone_id_not_found(self):
        """Test getting account by non-existent phone_id falls back to default."""
        account = get_whatsapp_account(phone_id="nonexistent_phone_id")
        # Should fall back to default incoming
        if account:
            self.assertTrue(account.is_default_incoming)

    def test_get_default_incoming_account(self):
        """Test getting default incoming account."""
        account = get_whatsapp_account(account_type='incoming')
        self.assertIsNotNone(account)
        self.assertEqual(account.is_default_incoming, 1)

    def test_get_default_outgoing_account(self):
        """Test getting default outgoing account."""
        account = get_whatsapp_account(account_type='outgoing')
        self.assertIsNotNone(account)
        self.assertEqual(account.is_default_outgoing, 1)




class TestGetNotificationsMap(IntegrationTestCase):
    """Tests for get_notifications_map utility."""

    def test_returns_dict(self):
        """Test that notifications map returns a dictionary."""
        result = get_notifications_map()
        self.assertIsInstance(result, dict)

    def test_maps_doctype_to_events(self):
        """Test the structure of notification map."""
        # Create a test notification
        if not frappe.db.exists("WhatsApp Account", "Test Utils Map Account"):
            account = frappe.get_doc({
                "doctype": "WhatsApp Account",
                "token": "test-token",
                "account_name": "Test Utils Map Account",
                "status": "Active",
                "url": "https://graph.facebook.com",
                "version": "v17.0",
                "phone_id": "utils_map_phone_id",
                "business_id": "utils_map_business_id",
                "app_id": "utils_map_app_id",
                "webhook_verify_token": "utils_map_verify_token",
            })
            account.insert(ignore_permissions=True)
            frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

        template_name = "test_utils_map_template-en"
        if not frappe.db.exists("WhatsApp Templates", template_name):
            doc = frappe.get_doc({
                "doctype": "WhatsApp Templates",
                "template_name": "test_utils_map_template",
                "actual_name": "test_utils_map_template",
                "template": "Hello",
                "category": "TRANSACTIONAL",
                "language": frappe.db.get_value("Language", {"language_code": "en"}) or "en",
                "language_code": "en",
                "whatsapp_account": "Test Utils Map Account",
                "status": "APPROVED",
                "id": "test_utils_map_tmpl_id",
            })
            doc.db_insert()
            frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

        if not frappe.db.exists("WhatsApp Notification", "Test Utils Map Notif"):
            frappe.get_doc({
                "doctype": "WhatsApp Notification",
                "notification_name": "Test Utils Map Notif",
                "notification_type": "DocType Event",
                "reference_doctype": "User",
                "field_name": "mobile_no",
                "doctype_event": "After Save",
                "template": template_name,
                "disabled": 0,
            }).insert(ignore_permissions=True)
            frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

        result = get_notifications_map()
        self.assertIn("User", result)
        self.assertIn("After Save", result["User"])
        self.assertIn("Test Utils Map Notif", result["User"]["After Save"])




class TestRunServerScriptForDocEvent(IntegrationTestCase):
    """Tests for run_server_script_for_doc_event."""

    def test_skips_during_install(self):
        """Test that it skips during install."""
        frappe.flags.in_install = True
        try:
            doc = frappe.get_doc("User", "Administrator")
            # Should not raise any error, just return
            run_server_script_for_doc_event(doc, "on_update")
        finally:
            frappe.flags.in_install = False

    def test_skips_during_migrate(self):
        """Test that it skips during migrate."""
        frappe.flags.in_migrate = True
        try:
            doc = frappe.get_doc("User", "Administrator")
            run_server_script_for_doc_event(doc, "on_update")
        finally:
            frappe.flags.in_migrate = False

    def test_skips_during_uninstall(self):
        """Test that it skips during uninstall."""
        frappe.flags.in_uninstall = True
        try:
            doc = frappe.get_doc("User", "Administrator")
            run_server_script_for_doc_event(doc, "on_update")
        finally:
            frappe.flags.in_uninstall = False

    def test_skips_unmapped_event(self):
        """Test that it skips events not in EVENT_MAP."""
        doc = frappe.get_doc("User", "Administrator")
        # 'random_event' is not in EVENT_MAP, should just return
        run_server_script_for_doc_event(doc, "random_event")




class TestTriggerWhatsAppNotifications(IntegrationTestCase):
    """Tests for trigger_whatsapp_notifications."""

    @patch("frappe_whatsapp.utils.frappe.get_doc")
    def test_trigger_by_frequency(self, mock_get_doc):
        """Test triggering notifications by frequency."""
        mock_notification = MagicMock()
        mock_get_doc.return_value = mock_notification

        # This will query for notifications with event_frequency="Daily"
        # and call send_scheduled_message on each
        trigger_whatsapp_notifications("Daily")




class TestBulkWhatsAppStatusReport(IntegrationTestCase):
    """Tests for Bulk WhatsApp Status report."""

    def test_get_columns(self):
        """Test get_columns returns expected columns."""
        columns = get_columns()
        self.assertIsInstance(columns, list)
        self.assertTrue(len(columns) > 0)

        field_names = [col["fieldname"] for col in columns]
        self.assertIn("name", field_names)
        self.assertIn("title", field_names)
        self.assertIn("recipient_count", field_names)
        self.assertIn("sent_count", field_names)
        self.assertIn("delivered_count", field_names)
        self.assertIn("read_count", field_names)
        self.assertIn("failed_count", field_names)
        self.assertIn("status", field_names)

    def test_execute_returns_columns_and_data(self):
        """Test execute returns tuple of columns and data."""
        columns, data = execute()
        self.assertIsInstance(columns, list)
        self.assertIsInstance(data, list)

    def test_execute_with_filters(self):
        """Test execute with date filters."""
        columns, data = execute(filters={
            "from_date": "2024-01-01",
            "to_date": "2099-12-31",
        })
        self.assertIsInstance(columns, list)
        self.assertIsInstance(data, list)

    def test_execute_with_status_filter(self):
        """Test execute with status filter."""
        columns, data = execute(filters={"status": "Completed"})
        self.assertIsInstance(data, list)

    def test_get_data_empty_filters(self):
        """Test get_data with empty filters returns list."""
        data = get_data({})
        self.assertIsInstance(data, list)
