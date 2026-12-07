"""FCRM conversation contract — webhook + multi-account routing.

Complements the existing utils/test_webhook.py (which already covers GET verify,
POST text/reaction/reply/button, and sent/delivered/read status). This file adds
the MULTI-ACCOUNT + failure-mode contract that regressions actually hide in:

  * inbound routed to the MATCHING WhatsApp Account by metadata.phone_number_id
    when several accounts exist,
  * an unknown phone_number_id drops the message (never mis-attributes it),
  * a `failed` status callback records failure_reason from errors[] (doco
    2026-07-11: video sends failed with no trace),
  * a status callback for a message this DB never stored is dropped quietly,
  * WhatsApp Account default in/out flags are mutually exclusive.

All outbound HTTP is mocked (make_post_request is patched) so a downstream
auto-reply can never reach live Meta with the broken lab token.

Merged here: test_webhook_receipts.py, test_receipt_pipeline.py, test_demo_inbound.py, test_private_inbound_media.py, test_coexistence.py, test_customer_activity.py, test_flow_endpoint.py.
- test_webhook_receipts: Real SQL receipt identity, caller-transaction isolation and batch decomposition.
- test_receipt_pipeline: Actual signed admission and receipt worker; SQL commit checkpoints stay isolated.
- test_demo_inbound: Tests for frappe_whatsapp.demo — synthetic inbound for Demo accounts.
- test_private_inbound_media: ARC-S2.1 / D5: the public→private migration of existing WhatsApp media.
- test_coexistence: Raw signed coexistence envelopes and actual projections; provider sends forbidden.
- test_customer_activity: WA atom-to-control seam with bounded trusted receipt doubles.
- test_flow_endpoint: The WhatsApp Flows endpoint answers only POSTs Meta signed, and writes only for a token this site sent.
"""

# Copyright (c) 2025, Shridhar Patil and Contributors
# See license.txt

import json
from unittest.mock import patch, MagicMock, PropertyMock

import frappe
from frappe_whatsapp.testing import IntegrationTestCase, make_default_account

from frappe_whatsapp.utils.webhook import (
    update_message_status,
    update_status,
    update_template_status,
)

from frappe.tests import IntegrationTestCase as IntegrationTestCase__conversation_webhook

# make_post_request is bound into the message doctype module — patch it there so
# any downstream Outgoing send (chatflow auto-reply) is a no-op, never live Meta.
_MPR = "frappe_whatsapp.transport.make_post_request"

_A = "Conv WH Account A"
_B = "Conv WH Account B"
_PID_A = "conv_wh_phone_A"
_PID_B = "conv_wh_phone_B"
_VT_A = "conv_wh_vt_A"
_VT_B = "conv_wh_vt_B"
import copy
import unittest
from frappe_whatsapp import webhook_receipts as receipts
from frappe_whatsapp.utils import signature, webhook
from frappe_whatsapp.frappe_whatsapp.tests.fakes import account, payload
import time
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from uuid import uuid4
from frappe.utils import convert_utc_to_system_timezone, now_datetime

from crm.api import conversations as control
from crm.api import outbox

from frappe_whatsapp import demo, transport

_LIVE = "DEMO-TEST-LIVE-ACC"
_DEMO = "DEMO-TEST-DEMO-ACC"
_FROM = "5215559990001"

import os
from frappe.tests import IntegrationTestCase as IntegrationTestCase__private_inbound_media

from frappe_whatsapp.patches import private_inbound_media as migration
import hashlib
import hmac
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from frappe_whatsapp import coexistence

from frappe_whatsapp import customer_activity as activity
from frappe_whatsapp.utils.signature import ScopedChange
from frappe_whatsapp.webhook_receipts import ReceiptError, canonical, digest

import ast
import inspect
from unittest.mock import Mock
from frappe.tests import IntegrationTestCase as IntegrationTestCase__flow_endpoint

from frappe_whatsapp import native_outbox
from frappe_whatsapp.frappe_whatsapp.api import flow_endpoint
from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_message.whatsapp_message import WhatsAppMessage

METHOD = "frappe_whatsapp.frappe_whatsapp.api.flow_endpoint.handle_flow_request"
SECRET = "fictional-app-secret-a"
# Copyright (c) 2025, Shridhar Patil and contributors
# For license information, please see license.txt

from frappe.tests.utils import FrappeTestCase




class TestWebhookHelpers(IntegrationTestCase):
    """Tests for webhook helper functions."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._ensure_test_account()

    @classmethod
    def _ensure_test_account(cls):
        if not frappe.db.exists("WhatsApp Account", "Test WA Webhook Account"):
            account = frappe.get_doc({
                "doctype": "WhatsApp Account",
                "token": "test-token",
                "account_name": "Test WA Webhook Account",
                "status": "Active",
                "url": "https://graph.facebook.com",
                "version": "v17.0",
                "phone_id": "webhook_test_phone_id",
                "business_id": "webhook_test_business_id",
                "app_id": "webhook_test_app_id",
                "webhook_verify_token": "webhook_test_verify_token",
                "is_default_incoming": 1,
                "is_default_outgoing": 1,
            })
            account.insert(ignore_permissions=True)
            from frappe.utils.password import set_encrypted_password
            set_encrypted_password("WhatsApp Account", account.name, "test_webhook_token", "token")
            frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

    def setUp(self):
        # Set password within each test's transaction scope
        from frappe.utils.password import set_encrypted_password
        set_encrypted_password("WhatsApp Account", "Test WA Webhook Account", "test_webhook_token", "token")

    def tearDown(self):
        for name in frappe.get_all("WhatsApp Message", filters={"message_id": ["like", "wamid.webhook_%"]}, pluck="name"):
            frappe.delete_doc("WhatsApp Message", name, force=True)
        for name in frappe.get_all("WhatsApp Notification Log", filters={"template": "Webhook"}, pluck="name"):
            frappe.delete_doc("WhatsApp Notification Log", name, force=True)
        frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

    def test_update_status_template_status(self):
        """Test update_status routes to template status update."""
        data = {
            "field": "message_template_status_update",
            "value": {
                "event": "APPROVED",
                "message_template_id": "999999",
            }
        }
        # Should not raise
        update_status(data, ("Test WA Webhook Account",))

    def test_update_message_status(self):
        """Test update_message_status updates WhatsApp Message status."""
        # Create a message first
        msg = frappe.get_doc({
            "doctype": "WhatsApp Message",
            "type": "Outgoing",
            "to": "919900112233",
            "message": "Status test",
            "message_id": "wamid.webhook_status_test",
            "content_type": "text",
            "whatsapp_account": "Test WA Webhook Account",
        })
        msg.flags.ignore_validate = True
        msg.db_insert()
        frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

        data = {
            "statuses": [{
                "id": "wamid.webhook_status_test",
                "status": "delivered",
                "conversation": {"id": "conv_123"}
            }]
        }
        update_message_status(data, ("Test WA Webhook Account",))

        msg.reload()
        self.assertEqual(msg.status, "delivered")
        self.assertEqual(msg.conversation_id, "conv_123")

    def test_update_message_status_without_conversation(self):
        """Test update_message_status when no conversation ID."""
        msg = frappe.get_doc({
            "doctype": "WhatsApp Message",
            "type": "Outgoing",
            "to": "919900112234",
            "message": "No conv test",
            "message_id": "wamid.webhook_no_conv",
            "content_type": "text",
            "whatsapp_account": "Test WA Webhook Account",
        })
        msg.flags.ignore_validate = True
        msg.db_insert()
        frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

        data = {
            "statuses": [{
                "id": "wamid.webhook_no_conv",
                "status": "sent",
            }]
        }
        update_message_status(data, ("Test WA Webhook Account",))

        msg.reload()
        self.assertEqual(msg.status, "sent")

    def test_update_template_status(self):
        """Test update_template_status updates template status via SQL."""
        # Create a template directly
        template_name = "test_webhook_tmpl-en"
        if not frappe.db.exists("WhatsApp Templates", template_name):
            doc = frappe.get_doc({
                "doctype": "WhatsApp Templates",
                "template_name": "test_webhook_tmpl",
                "actual_name": "test_webhook_tmpl",
                "template": "Webhook test template",
                "category": "TRANSACTIONAL",
                "language": frappe.db.get_value("Language", {"language_code": "en"}) or "en",
                "language_code": "en",
                "whatsapp_account": "Test WA Webhook Account",
                "status": "PENDING",
                "id": "webhook_tmpl_id_123",
            })
            doc.db_insert()
            frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

        data = {
            "event": "APPROVED",
            "message_template_id": "webhook_tmpl_id_123",
        }
        update_template_status(data, ("Test WA Webhook Account",))

        status = frappe.db.get_value("WhatsApp Templates", {"id": "webhook_tmpl_id_123"}, "status")
        self.assertEqual(status, "APPROVED")




class TestWebhookEndpoint(IntegrationTestCase):
    """Tests for the webhook endpoint."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if not frappe.db.exists("WhatsApp Account", "Test WA Webhook EP Account"):
            account = frappe.get_doc({
                "doctype": "WhatsApp Account",
                "token": "test-token",
                "account_name": "Test WA Webhook EP Account",
                "status": "Active",
                "url": "https://graph.facebook.com",
                "version": "v17.0",
                "phone_id": "webhook_ep_phone_id",
                "business_id": "webhook_ep_business_id",
                "app_id": "webhook_ep_app_id",
                "webhook_verify_token": "Test WA Webhook EP Account",
                "is_default_incoming": 1,
                "is_default_outgoing": 1,
            })
            account.insert(ignore_permissions=True)
            from frappe.utils.password import set_encrypted_password
            set_encrypted_password("WhatsApp Account", account.name, "ep_token", "token")
            frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

    def setUp(self):
        # Set password within each test's transaction scope
        from frappe.utils.password import set_encrypted_password
        set_encrypted_password("WhatsApp Account", "Test WA Webhook EP Account", "ep_token", "token")
        set_encrypted_password("WhatsApp Account", "Test WA Webhook EP Account", "ep-secret", "app_secret")
        # Exercise existing consumer behavior through a signed HTTP envelope;
        # the dedicated receipt suite separately proves persistence/worker faults.
        def consume(events):
            from frappe_whatsapp.utils import signature, webhook
            accounts = signature._accounts()
            for event in events:
                for scoped in signature.scope_payload({"object": "whatsapp_business_account", "entry": [{
                    "id": event["payload"]["business_id"], "changes": [event["payload"]["change"]]}]},
                    accounts, event["app_id"]):
                    webhook.process_change(scoped)
        pump = patch("frappe_whatsapp.webhook_receipts.record_events", side_effect=consume)
        pump.start()
        self.addCleanup(pump.stop)
        make_default_account("Test WA Webhook EP Account")

    def tearDown(self):
        for name in frappe.get_all("WhatsApp Message", filters={"message_id": ["like", "wamid.webhook_ep_%"]}, pluck="name"):
            frappe.delete_doc("WhatsApp Message", name, force=True)
        for name in frappe.get_all("WhatsApp Notification Log", filters={"template": "Webhook"}, pluck="name"):
            frappe.delete_doc("WhatsApp Notification Log", name, force=True)
        for name in frappe.get_all("WhatsApp Profiles", filters={"number": ["like", "9199%"]}, pluck="name"):
            frappe.delete_doc("WhatsApp Profiles", name, force=True)
        frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

    def _make_mock_request(self, method="GET"):
        """Sign the completed fixture envelope as an actual Meta POST."""
        from frappe_whatsapp.utils.signature import expected_signature
        def raw():
            data = json.loads(json.dumps(frappe.local.form_dict))
            data["object"] = "whatsapp_business_account"
            for entry in data.get("entry", []):
                entry["id"] = "webhook_ep_business_id"
                for change in entry["changes"]:
                    change.setdefault("field", "messages")
                    value = change["value"]
                    if change["field"] == "messages":
                        value.setdefault("metadata", {"phone_number_id": "webhook_ep_phone_id"})
                    for contact in value.get("contacts", []):
                        contact.setdefault("wa_id", (value.get("messages") or [{}])[0].get("from"))
            return json.dumps(data).encode()
        req = MagicMock(method=method)
        req.get_data.side_effect = raw
        req.headers.get.side_effect = lambda key: expected_signature("ep-secret", raw())
        return req

    def test_webhook_get_verification(self):
        """Test GET webhook verification."""
        mock_request = self._make_mock_request("GET")
        frappe.local.form_dict = frappe._dict({
            "hub.challenge": "test_challenge_123",
            "hub.verify_token": "Test WA Webhook EP Account",
            "hub.mode": "subscribe",
        })

        with patch("frappe_whatsapp.utils.webhook.frappe.request", mock_request):
            from frappe_whatsapp.utils.webhook import webhook
            response = webhook()
            self.assertEqual(response.status_code, 200)

    def test_webhook_get_wrong_token(self):
        """Test GET webhook with wrong verify token."""
        mock_request = self._make_mock_request("GET")
        frappe.local.form_dict = frappe._dict({
            "hub.challenge": "test_challenge",
            "hub.verify_token": "wrong_token",
        })

        with patch("frappe_whatsapp.utils.webhook.frappe.request", mock_request):
            from frappe_whatsapp.utils.webhook import webhook
            with self.assertRaises(frappe.ValidationError):
                webhook()

    def test_webhook_post_text_message(self):
        """Test POST webhook with incoming text message."""
        mock_request = self._make_mock_request("POST")
        payload = {
            "entry": [{
                "changes": [{
                    "value": {
                        "metadata": {"phone_number_id": "webhook_ep_phone_id"},
                        "contacts": [{"profile": {"name": "Test Sender"}}],
                        "messages": [{
                            "from": "919900112288",
                            "id": "wamid.webhook_ep_text_1",
                            "type": "text",
                            "text": {"body": "Hello from webhook test"},
                        }]
                    }
                }]
            }]
        }
        frappe.local.form_dict = frappe._dict(payload)

        with patch("frappe_whatsapp.utils.webhook.frappe.request", mock_request):
            from frappe_whatsapp.utils.webhook import webhook
            webhook()

        self.assertTrue(
            frappe.db.exists("WhatsApp Message", {"message_id": "wamid.webhook_ep_text_1"})
        )
        msg = frappe.get_doc("WhatsApp Message", {"message_id": "wamid.webhook_ep_text_1"})
        self.assertEqual(msg.type, "Incoming")
        self.assertEqual(msg.message, "Hello from webhook test")
        self.assertEqual(msg.content_type, "text")

    def test_webhook_post_reaction_message(self):
        """Test POST webhook with reaction message."""
        mock_request = self._make_mock_request("POST")
        payload = {
            "entry": [{
                "changes": [{
                    "value": {
                        "metadata": {"phone_number_id": "webhook_ep_phone_id"},
                        "contacts": [{"profile": {"name": "Reactor"}}],
                        "messages": [{
                            "from": "919900112289",
                            "id": "wamid.webhook_ep_reaction_1",
                            "type": "reaction",
                            "reaction": {
                                "emoji": "\U0001f44d",
                                "message_id": "wamid.original_reacted_to"
                            },
                        }]
                    }
                }]
            }]
        }
        frappe.local.form_dict = frappe._dict(payload)

        with patch("frappe_whatsapp.utils.webhook.frappe.request", mock_request):
            from frappe_whatsapp.utils.webhook import webhook
            webhook()

        self.assertTrue(
            frappe.db.exists("WhatsApp Message", {"message_id": "wamid.webhook_ep_reaction_1"})
        )
        msg = frappe.get_doc("WhatsApp Message", {"message_id": "wamid.webhook_ep_reaction_1"})
        self.assertEqual(msg.content_type, "reaction")
        self.assertEqual(msg.message, "\U0001f44d")

    def test_webhook_post_button_message(self):
        """Test POST webhook with button reply message."""
        mock_request = self._make_mock_request("POST")
        payload = {
            "entry": [{
                "changes": [{
                    "value": {
                        "metadata": {"phone_number_id": "webhook_ep_phone_id"},
                        "contacts": [{"profile": {"name": "Button User"}}],
                        "messages": [{
                            "from": "919900112290",
                            "id": "wamid.webhook_ep_button_1",
                            "type": "button",
                            "button": {"text": "Yes, confirm"},
                        }]
                    }
                }]
            }]
        }
        frappe.local.form_dict = frappe._dict(payload)

        with patch("frappe_whatsapp.utils.webhook.frappe.request", mock_request):
            from frappe_whatsapp.utils.webhook import webhook
            webhook()

        msg = frappe.get_doc("WhatsApp Message", {"message_id": "wamid.webhook_ep_button_1"})
        self.assertEqual(msg.content_type, "button")
        self.assertEqual(msg.message, "Yes, confirm")

    def test_webhook_post_reply_message(self):
        """Test POST webhook with reply context."""
        mock_request = self._make_mock_request("POST")
        payload = {
            "entry": [{
                "changes": [{
                    "value": {
                        "metadata": {"phone_number_id": "webhook_ep_phone_id"},
                        "contacts": [{"profile": {"name": "Reply User"}}],
                        "messages": [{
                            "from": "919900112291",
                            "id": "wamid.webhook_ep_reply_1",
                            "type": "text",
                            "text": {"body": "This is a reply"},
                            "context": {"id": "wamid.original_msg_replied_to"},
                        }]
                    }
                }]
            }]
        }
        frappe.local.form_dict = frappe._dict(payload)

        with patch("frappe_whatsapp.utils.webhook.frappe.request", mock_request):
            from frappe_whatsapp.utils.webhook import webhook
            webhook()

        msg = frappe.get_doc("WhatsApp Message", {"message_id": "wamid.webhook_ep_reply_1"})
        self.assertEqual(msg.is_reply, 1)
        self.assertEqual(msg.reply_to_message_id, "wamid.original_msg_replied_to")

    def test_webhook_post_status_update(self):
        """Test POST webhook with status update (no messages)."""
        # Create a message to update
        msg = frappe.get_doc({
            "doctype": "WhatsApp Message",
            "type": "Outgoing",
            "to": "919900112292",
            "message": "Status update test",
            "message_id": "wamid.webhook_ep_status_1",
            "content_type": "text",
            "whatsapp_account": "Test WA Webhook EP Account",
        })
        msg.flags.ignore_validate = True
        msg.db_insert()
        frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

        mock_request = self._make_mock_request("POST")
        payload = {
            "entry": [{
                "changes": [{
                    "field": "messages",
                    "value": {
                        "metadata": {"phone_number_id": "webhook_ep_phone_id"},
                        "statuses": [{
                            "id": "wamid.webhook_ep_status_1",
                            "status": "read",
                            "conversation": {"id": "conv_456"}
                        }]
                    }
                }]
            }]
        }
        frappe.local.form_dict = frappe._dict(payload)

        with patch("frappe_whatsapp.utils.webhook.frappe.request", mock_request):
            from frappe_whatsapp.utils.webhook import webhook
            webhook()

        msg.reload()
        self.assertEqual(msg.status, "read")
        self.assertEqual(msg.conversation_id, "conv_456")

    def test_webhook_post_template_status_update(self):
        """Template status updates have no metadata.phone_number_id; the handler
        must still route them to update_status. Regression for PR #231."""
        template_id = "webhook_ep_tmpl_id_status"
        template_name = "ep_status_template-en"

        # Seed the template (or reset its status if a prior run left it APPROVED)
        if frappe.db.exists("WhatsApp Templates", template_name):
            frappe.db.set_value(
                "WhatsApp Templates", template_name, "status", "PENDING"
            )
        else:
            doc = frappe.get_doc({
                "doctype": "WhatsApp Templates",
                "template_name": "ep_status_template",
                "actual_name": "ep_status_template",
                "template": "Status webhook regression template",
                "category": "TRANSACTIONAL",
                "language": frappe.db.get_value("Language", {"language_code": "en"}) or "en",
                "language_code": "en",
                "whatsapp_account": "Test WA Webhook EP Account",
                "status": "PENDING",
                "id": template_id,
            })
            doc.db_insert()
        frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

        mock_request = self._make_mock_request("POST")
        payload = {
            "entry": [{
                "changes": [{
                    "field": "message_template_status_update",
                    "value": {
                        "event": "APPROVED",
                        "message_template_id": template_id,
                        "message_template_name": "ep_status_template",
                        "message_template_language": "en_US",
                        "reason": None,
                    },
                }],
            }],
        }
        frappe.local.form_dict = frappe._dict(payload)

        with patch("frappe_whatsapp.utils.webhook.frappe.request", mock_request):
            from frappe_whatsapp.utils.webhook import webhook
            webhook()

        status = frappe.db.get_value(
            "WhatsApp Templates", {"id": template_id}, "status"
        )
        self.assertEqual(status, "APPROVED")

    def test_webhook_creates_notification_log(self):
        """Test that webhook POST creates a notification log entry."""
        mock_request = self._make_mock_request("POST")
        payload = {
            "entry": [{
                "changes": [{
                    "value": {
                        "metadata": {"phone_number_id": "webhook_ep_phone_id"},
                        "contacts": [{"profile": {"name": "Log Test"}}],
                        "messages": [{
                            "from": "919900112293",
                            "id": "wamid.webhook_ep_log_1",
                            "type": "text",
                            "text": {"body": "Log test"},
                        }]
                    }
                }]
            }]
        }
        frappe.local.form_dict = frappe._dict(payload)

        with patch("frappe_whatsapp.utils.webhook.frappe.request", mock_request):
            from frappe_whatsapp.utils.webhook import webhook
            webhook()

        # Should have created a notification log
        logs = frappe.get_all("WhatsApp Notification Log", filters={"template": "Webhook"})
        self.assertTrue(len(logs) > 0)




def _account(name, phone_id, verify_token, incoming=0, outgoing=0):
	if frappe.db.exists("WhatsApp Account", name):
		frappe.delete_doc("WhatsApp Account", name, force=True, ignore_permissions=True)
	acct = frappe.get_doc(
	 {
	  "doctype": "WhatsApp Account",
	  "token": "test-token",
	  "account_name": name,
	  "status": "Active",
	  "url": "https://graph.facebook.com",
	  "version": "v19.0",
	  "phone_id": phone_id,
	  "business_id": f"{phone_id}_biz",
	  "app_id": f"{phone_id}_app",
	  "app_secret": f"{phone_id}_secret",
	  "webhook_verify_token": verify_token,
	  "is_default_incoming": incoming,
	  "is_default_outgoing": outgoing,
	 }
	)
	acct.insert(ignore_permissions=True)
	from frappe.utils.password import set_encrypted_password

	set_encrypted_password("WhatsApp Account", acct.name, "lab-fake-token", "token")
	return acct.name




def _text_payload(phone_id, sender, msg_id, body="hola"):
	return {
	 "entry": [
	  {
	   "changes": [
	    {
	     "value": {
	      "metadata": {"phone_number_id": phone_id},
	      "contacts": [{"profile": {"name": "Conv WH Sender"}}],
	      "messages": [
	       {"from": sender, "id": msg_id, "type": "text", "text": {"body": body}}
	      ],
	     }
	    }
	   ]
	  }
	 ]
	}




def _status_payload(msg_id, status, errors=None, conversation=None):
	value = {"statuses": [{"id": msg_id, "status": status}]}
	if conversation:
		value["statuses"][0]["conversation"] = {"id": conversation}
	if errors:
		value["statuses"][0]["errors"] = errors
	return {"entry": [{"changes": [{"field": "messages", "value": value}]}]}




class TestWebhookRouting(IntegrationTestCase__conversation_webhook):
	def setUp(self):
		self.acct_a = _account(_A, _PID_A, _VT_A)
		self.acct_b = _account(_B, _PID_B, _VT_B)
		p = patch(_MPR, return_value={"messages": [{"id": "wamid.mock"}]})
		p.start()
		self.addCleanup(p.stop)

	def _post(self, payload):
		from frappe_whatsapp.utils import signature, webhook
		payload["object"] = "whatsapp_business_account"
		phone = _PID_B
		for entry in payload["entry"]:
			for change in entry["changes"]:
				change.setdefault("field", "messages")
				value = change["value"]
				value.setdefault("metadata", {"phone_number_id": _PID_B})
				phone = value["metadata"]["phone_number_id"]
				for contact in value.get("contacts", []):
					contact.setdefault("wa_id", (value.get("messages") or [{}])[0].get("from"))
			entry["id"] = f"{phone}_biz"
		req = MagicMock(method="POST")
		req.get_data.return_value = json.dumps(payload).encode()
		req.headers = {"X-Hub-Signature-256": signature.expected_signature(f"{phone}_secret", req.get_data())}
		with patch.object(frappe, "request", req):
		 # Domain/media regression: consume verified changes synchronously.
		 # Durable receipt/worker behavior has its own real-SQL suite.
			return [webhook.process_change(scoped) for scoped in signature.verify_request()]

	def _get(self, verify_token, challenge="chal-123"):
		req = MagicMock()
		req.method = "GET"
		frappe.local.form_dict = frappe._dict(
		 {"hub.challenge": challenge, "hub.verify_token": verify_token, "hub.mode": "subscribe"}
		)
		with patch("frappe_whatsapp.utils.webhook.frappe.request", req):
			from frappe_whatsapp.utils.webhook import webhook

			return webhook()

 # --- GET handshake ---

	def test_get_handshake_echoes_challenge_for_matching_account(self):
		resp = self._get(_VT_B, challenge="echo-me-42")
		self.assertEqual(resp.status_code, 200)
		self.assertEqual(resp.get_data(as_text=True), "echo-me-42")

	def test_get_handshake_rejects_unknown_token(self):
		with self.assertRaises(frappe.ValidationError):
			self._get("no-such-verify-token")

 # --- POST inbound routing by phone_number_id (multi-account) ---

	def test_inbound_routes_to_matching_account_by_phone_id(self):
		self._post(_text_payload(_PID_B, "5215551234501", "wamid.conv_wh_route_b"))
		self._post(_text_payload(_PID_A, "5215551234502", "wamid.conv_wh_route_a"))

		mb = frappe.get_doc("WhatsApp Message", {"message_id": "wamid.conv_wh_route_b"})
		self.assertEqual(mb.whatsapp_account, self.acct_b)
		self.assertEqual(mb.type, "Incoming")
		self.assertEqual(mb.get("from"), "5215551234501")
		self.assertEqual(mb.message, "hola")

		ma = frappe.get_doc("WhatsApp Message", {"message_id": "wamid.conv_wh_route_a"})
		self.assertEqual(ma.whatsapp_account, self.acct_a)

	def test_unknown_phone_id_creates_no_message_even_with_a_default(self):
		"""Audit H2: an unmatched phone_id must NOT fall back to the default account
		(that cross-attributes inbound to the wrong shop). Even with a default present,
		the inbound is dropped."""
		_account("Conv WH Default", "conv_wh_default_pid", "conv_wh_default_vt", incoming=1, outgoing=1)
		with self.assertRaises(frappe.PermissionError):
			self._post(_text_payload("phone_id_no_account", "5215551234599", "wamid.conv_wh_unknown"))
		self.assertFalse(
		 frappe.db.exists("WhatsApp Message", {"message_id": "wamid.conv_wh_unknown"})
		)

 # --- malformed payloads (audit L1) ---
 # (media-ingestion resilience, audit H1, lives in TestWebhookMedia below)

	def test_empty_entry_arrays_do_not_500(self):
	 # Meta virtually always sends non-empty arrays, but an empty one must drop
	 # cleanly (IndexError), never 500 into a Meta retry.
		self._post({"entry": []})
		self._post({"entry": [{"changes": []}]})

 # --- status callbacks ---

	def test_failed_status_records_failure_reason(self):
		"""A failed send must persist Meta's errors[] so the failure is diagnosable
		(doco 2026-07-11: video sends failed silently)."""
		msg = frappe.get_doc(
		 {
		  "doctype": "WhatsApp Message",
		  "type": "Outgoing",
		  "to": "5215551234510",
		  "message": "outbound",
		  "message_id": "wamid.conv_wh_status_fail",
		  "content_type": "text",
		  "whatsapp_account": self.acct_b,
		 }
		)
		msg.flags.ignore_validate = True
		msg.db_insert()

		self._post(
		 _status_payload(
		  "wamid.conv_wh_status_fail",
		  "failed",
		  errors=[
		   {
		    "code": 131047,
		    "title": "Re-engagement message",
		    "error_data": {"details": "Message failed: outside 24h window"},
		   }
		  ],
		 )
		)
		msg.reload()
		self.assertEqual(msg.status, "failed")
		self.assertIn("131047", msg.failure_reason or "")
		self.assertIn("outside 24h window", msg.failure_reason or "")

	def test_status_for_unknown_message_is_dropped_quietly(self):
	 # Must NOT raise (a 500 here makes Meta retry-storm); no row to update.
		self._post(_status_payload("wamid.never_stored_by_this_db", "delivered"))




def _image_payload(phone_id, sender, msg_id, caption="", extra_messages=None):
	messages = list(extra_messages or [])
	messages.append(
	 {"from": sender, "id": msg_id, "type": "image", "image": {"id": "conv_media_1", "caption": caption}}
	)
	return {
	 "entry": [
	  {
	   "changes": [
	    {
	     "value": {
	      "metadata": {"phone_number_id": phone_id},
	      "contacts": [{"profile": {"name": "Conv WH Sender"}}],
	      "messages": messages,
	     }
	    }
	   ]
	  }
	 ]
	}




class TestWebhookMedia(IntegrationTestCase__conversation_webhook):
	"""H1 regression guard: inbound media must NEVER be silently lost, and a media
	fetch failure must never abort the batch (webhook 200s to Meta → no retry)."""

	def setUp(self):
		self.acct_a = _account(_A, _PID_A, _VT_A)
		p = patch(_MPR, return_value={"messages": [{"id": "wamid.mock"}]})
		p.start()
		self.addCleanup(p.stop)

	_post = TestWebhookRouting._post

	def test_media_fetch_failure_still_creates_placeholder_row(self):
		import requests as requests_lib

		bad = MagicMock()
		bad.status_code = 404
		bad.raise_for_status.side_effect = requests_lib.exceptions.HTTPError("404")
		with patch("frappe_whatsapp.utils.webhook.transport.raw", return_value=bad):
			self._post(_image_payload(_PID_A, "5215551234520", "wamid.conv_media_lost"))

		msg = frappe.get_doc("WhatsApp Message", {"message_id": "wamid.conv_media_lost"})
		self.assertEqual(msg.content_type, "image")
		self.assertEqual(msg.message, "[media no recuperable]")
		self.assertFalse(msg.attach)

	def test_media_timeout_does_not_lose_sibling_text_in_batch(self):
		import requests as requests_lib

		text_sibling = {
		 "from": "5215551234521",
		 "id": "wamid.conv_media_sibling_text",
		 "type": "text",
		 "text": {"body": "texto que no debe perderse"},
		}
		with patch(
		 "frappe_whatsapp.utils.webhook.transport.raw",
		 side_effect=requests_lib.exceptions.Timeout("stalled CDN"),
		):
			self._post(
			 _image_payload(
			  _PID_A, "5215551234521", "wamid.conv_media_timeout",
			  caption="foto", extra_messages=[text_sibling],
			 )
			)

		sib = frappe.get_doc("WhatsApp Message", {"message_id": "wamid.conv_media_sibling_text"})
		self.assertEqual(sib.message, "texto que no debe perderse")
		med = frappe.get_doc("WhatsApp Message", {"message_id": "wamid.conv_media_timeout"})
		# caption survives as the bubble text; no placeholder needed
		self.assertEqual(med.message, "foto")
		self.assertFalse(med.attach)

	def test_media_happy_path_attaches_file(self):
		meta_resp = MagicMock()
		meta_resp.status_code = 200
		meta_resp.raise_for_status.return_value = None
		meta_resp.json.return_value = {
		 "url": "https://cdn.example/media/conv_media_1",
		 "mime_type": "image/png",
		}
		bin_resp = MagicMock()
		bin_resp.status_code = 200
		bin_resp.raise_for_status.return_value = None
		# Frappe's File save runs the bytes through PIL — must be a real image.
		bin_resp.content = (
		 b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
		 b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\xf8\xff"
		 b"\xff?\x00\x05\xfe\x02\xfe\xa75\x81\x84\x00\x00\x00\x00IEND\xaeB`\x82"
		)
		with patch(
		 "frappe_whatsapp.utils.webhook.transport.raw", side_effect=[meta_resp, bin_resp]
		):
			self._post(_image_payload(_PID_A, "5215551234522", "wamid.conv_media_ok", caption="ok"))

		msg = frappe.get_doc("WhatsApp Message", {"message_id": "wamid.conv_media_ok"})
		self.assertEqual(msg.message, "ok")
		self.assertTrue(msg.attach)
		self.assertTrue(
		 frappe.db.exists(
		  "File",
		  {"attached_to_doctype": "WhatsApp Message", "attached_to_name": msg.name},
		 )
		)

	def test_inbound_media_is_private(self):
		"""Customer media is never reachable by a public /files/ URL (ARC-S2.1)."""
		meta_resp = MagicMock()
		meta_resp.status_code = 200
		meta_resp.raise_for_status.return_value = None
		meta_resp.json.return_value = {
		 "url": "https://cdn.example/media/conv_media_1",
		 "mime_type": "image/png",
		}
		bin_resp = MagicMock()
		bin_resp.raise_for_status.return_value = None
		# A real 1x1 PNG: Frappe validates image bytes on save.
		bin_resp.content = (
		 b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
		 b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\xf8\xff"
		 b"\xff?\x00\x05\xfe\x02\xfe\xa75\x81\x84\x00\x00\x00\x00IEND\xaeB`\x82"
		)
		with patch(
		 "frappe_whatsapp.utils.webhook.transport.raw", side_effect=[meta_resp, bin_resp]
		):
			self._post(_image_payload(_PID_A, "5215551234523", "wamid.conv_media_private"))

		msg = frappe.get_doc("WhatsApp Message", {"message_id": "wamid.conv_media_private"})
		self.assertTrue(msg.attach.startswith("/private/files/"), msg.attach)
		file = frappe.get_doc(
		 "File", {"attached_to_doctype": "WhatsApp Message", "attached_to_name": msg.name}
		)
		self.assertEqual(file.is_private, 1)
		self.assertEqual(file.file_url, msg.attach)




class TestAccountDefaultsExclusive(IntegrationTestCase__conversation_webhook):
	"""WhatsApp Account.there_must_be_only_one_default — inbound routing relies on a
	single default per direction when phone_id doesn't match."""

	def test_default_incoming_is_exclusive(self):
		c = _account("Conv Excl In C", "conv_excl_in_c", "vt_c_in", incoming=1)
		d = _account("Conv Excl In D", "conv_excl_in_d", "vt_d_in", incoming=1)
		self.assertEqual(frappe.db.get_value("WhatsApp Account", c, "is_default_incoming"), 0)
		self.assertEqual(frappe.db.get_value("WhatsApp Account", d, "is_default_incoming"), 1)

	def test_default_outgoing_is_exclusive(self):
		c = _account("Conv Excl Out C", "conv_excl_out_c", "vt_c_out", outgoing=1)
		d = _account("Conv Excl Out D", "conv_excl_out_d", "vt_d_out", outgoing=1)
		self.assertEqual(frappe.db.get_value("WhatsApp Account", c, "is_default_outgoing"), 0)
		self.assertEqual(frappe.db.get_value("WhatsApp Account", d, "is_default_outgoing"), 1)

	def test_default_handover_from_both_flags_account_leaves_a_default(self):
		"""Regression: un-defaulting the old default via doc.save() re-entered ITS
		exclusivity hook, which re-claimed the flag and zeroed the NEW account —
		when the old default held BOTH flags the ping-pong ended with NO default
		at all (every outgoing send then threw). db_set fix keeps exactly one."""
		old = _account("Conv Excl Both Old", "conv_excl_both_old", "vt_both_old", incoming=1, outgoing=1)
		new = _account("Conv Excl Both New", "conv_excl_both_new", "vt_both_new", incoming=1, outgoing=1)
		for field in ("is_default_incoming", "is_default_outgoing"):
			self.assertEqual(frappe.db.get_value("WhatsApp Account", new, field), 1)
			self.assertEqual(frappe.db.get_value("WhatsApp Account", old, field), 0)
			holders = frappe.get_all("WhatsApp Account", filters={field: 1}, pluck="name")
			self.assertEqual(holders, [new])




class TestGetWhatsAppAccountResolution(IntegrationTestCase__conversation_webhook):
	"""Audit H2 + L2 — the account resolver + format_number defensive edges."""

	def test_unmatched_phone_id_returns_none_not_default(self):
		from frappe_whatsapp.utils import get_whatsapp_account

		acct = _account("Conv Resolve Default", "conv_resolve_pid", "conv_resolve_vt", incoming=1)
		# phone_id supplied but unmatched -> None (no default fallback)
		self.assertIsNone(get_whatsapp_account("phone_id_that_matches_nothing"))
		# a matched phone_id resolves to that account
		self.assertEqual(get_whatsapp_account("conv_resolve_pid").name, acct)
		# phone_id=None keeps the default-selection fallback (outgoing/template paths)
		self.assertEqual(get_whatsapp_account(None, "incoming").name, acct)

	def test_format_number_none_returns_none(self):
		from frappe_whatsapp.utils import format_number

		self.assertIsNone(format_number(None))
		self.assertEqual(format_number("+5215551234567"), "5215551234567")
		self.assertEqual(format_number("5215551234567"), "5215551234567")




def event(identity="fictional-event-1", **overrides):
    return {"provider": "WhatsApp", "account_id": "fictional-phone", "app_id": "fictional-app",
            "event_type": "message", "event_id": identity,
            "payload": {"fictional": True, "id": identity}, **overrides}




class TestWebhookReceipts(unittest.TestCase):
    def setUp(self):
        frappe.set_user("Administrator")
        self.assertTrue(receipts.ready(), "Guarded receipt schema migration required")
        self.point = "receipt_test_" + frappe.generate_hash(length=8)
        frappe.db.savepoint(self.point)
        self.commit_functions = list(frappe.db.after_commit._functions)

    def tearDown(self):
        frappe.db.rollback(save_point=self.point)
        frappe.db.after_commit._functions.clear()
        frappe.db.after_commit._functions.extend(self.commit_functions)

    def test_post_records_again_on_a_fresh_snapshot_after_a_lost_insert_race(self):
        names = ["fictional-receipt"]
        with patch.object(signature, "verify_request", return_value=[]), \
                patch.object(receipts, "record_events",
                             side_effect=[frappe.QueryDeadlockError("1020"), names]) as record, \
                patch.object(frappe.db, "rollback") as rollback:
            self.assertEqual(webhook.post(), names)
        rollback.assert_called_once_with()
        self.assertEqual(record.call_count, 2)
        self.assertEqual(record.call_args_list[0], record.call_args_list[1])

    def test_post_lets_a_second_lost_race_reach_meta_for_its_retry(self):
        with patch.object(signature, "verify_request", return_value=[]), \
                patch.object(receipts, "record_events",
                             side_effect=frappe.QueryDeadlockError("1020")) as record, \
                patch.object(frappe.db, "rollback") as rollback, \
                self.assertRaises(frappe.QueryDeadlockError):
            webhook.post()
        self.assertEqual(record.call_count, 2)
        rollback.assert_called_once_with()

    def test_duplicate_preserves_earlier_caller_work(self):
        todo = frappe.get_doc({"doctype": "ToDo", "description": "Fictional Meta transaction anchor"}).insert()
        first = receipts.record_events([event()])
        repeated = receipts.record_events([event()])
        self.assertEqual(first, repeated)
        self.assertTrue(frappe.db.exists("ToDo", todo.name))
        self.assertEqual(frappe.db.count(receipts.DOCTYPE, {"event_key": first[0]}), 1)

    def test_record_never_commits_and_does_not_enqueue_before_commit(self):
        with patch.object(frappe.db, "commit") as commit, patch.object(frappe, "enqueue") as enqueue:
            names = receipts.record_events([event()])
        commit.assert_not_called()
        enqueue.assert_not_called()
        self.assertEqual(frappe.db.get_value(receipts.DOCTYPE, names[0], "state"), "Pending")

    def test_invalid_later_event_does_not_insert_earlier(self):
        valid = event()
        key = receipts._prepare(valid)["event_key"]
        with self.assertRaises(receipts.ReceiptError):
            receipts.record_events([valid, event("bad", account_id="")])
        self.assertFalse(frappe.db.exists(receipts.DOCTYPE, key))

    def test_account_app_and_provider_namespaces_are_distinct(self):
        events = [event(), event(account_id="other"), event(app_id="other"), event(provider="Instagram")]
        names = receipts.record_events(events)
        self.assertEqual(len(set(names)), 4)

    def test_reordered_batch_converges(self):
        events = [event(str(n)) for n in range(5)]
        names = receipts.record_events(events)
        self.assertEqual(set(names), set(receipts.record_events(list(reversed(events)) + events)))
        self.assertEqual(frappe.db.count(receipts.DOCTYPE, {"name": ["in", names]}), 5)

    def test_replay_preserves_original_evidence(self):
        name = receipts.record_events([event()])[0]
        receipts.record_events([event(payload={"fictional": "changed"})])
        self.assertEqual(json.loads(frappe.db.get_value(receipts.DOCTYPE, name, "payload")), event()["payload"])

    def test_generic_update_cannot_rewrite_receipt(self):
        name = receipts.record_events([event()])[0]
        doc = frappe.get_doc(receipts.DOCTYPE, name)
        doc.payload = '{}'
        with self.assertRaises(frappe.ValidationError):
            doc.save(ignore_permissions=True)

    def test_guest_and_sales_roles_cannot_read_receipt(self):
        name = receipts.record_events([event()])[0]
        doc = frappe.get_doc(receipts.DOCTYPE, name)
        self.assertFalse(frappe.has_permission(receipts.DOCTYPE, "read", doc=doc, user="Guest"))
        permissions = frappe.get_meta(receipts.DOCTYPE).permissions
        self.assertEqual({p.role for p in permissions if p.read}, {"System Manager"})
        self.assertFalse(any(p.create or p.write or p.delete for p in permissions))

    def test_enqueue_failure_retains_pending(self):
        names = receipts.record_events([event()])
        with patch.object(frappe, "enqueue", side_effect=RuntimeError("fictional queue outage")):
            receipts.enqueue_receipts(names)
        self.assertEqual(frappe.db.get_value(receipts.DOCTYPE, names[0], "state"), "Pending")

    def test_statuses_ride_default_so_a_message_never_waits_behind_them(self):
        names = receipts.record_events([event("fictional-msg"), event("fictional-status", event_type="status")])
        with patch.object(frappe, "enqueue") as enqueue:
            receipts.enqueue_receipts(names)  # kinds read back from the table
        queues = {call.kwargs["receipt_name"]: call.kwargs["queue"] for call in enqueue.call_args_list}
        kinds = dict(frappe.db.sql(f"SELECT name, event_type FROM `tab{receipts.DOCTYPE}` WHERE name IN %s",
                                   (tuple(names),)))
        self.assertEqual({kinds[name]: queue for name, queue in queues.items()},
                         {"message": "short", "status": "default"})

    def test_after_commit_marks_the_sender_until_a_worker_consumes_it(self):
        sender = "5210000000001"
        incoming = event("fictional-incoming", payload={"change": {"value": {"messages": [{"from": sender}]}}})
        names = receipts.record_events([incoming, event("fictional-out", event_type="status")])
        frappe.cache.delete_value(receipts.INBOUND_KEY.format(sender))
        self.assertEqual(receipts.pending_messages_from(sender), 0)
        with patch.object(frappe, "enqueue") as enqueue:
            frappe.db.after_commit._functions[-1]()  # what runs once the request commits
        self.assertEqual(enqueue.call_count, 2)
        self.assertEqual(receipts.pending_messages_from(sender), 1)  # the status names nobody
        self.assertEqual(receipts.pending_messages_from("5210000000002"), 0)
        row = frappe.db.get_value(receipts.DOCTYPE, names[0] if frappe.db.get_value(
            receipts.DOCTYPE, names[0], "event_type") == "message" else names[1],
            ["name", "provider", "event_type", "payload"], as_dict=True)
        receipts._unmark_inbound(row)
        self.assertEqual(receipts.pending_messages_from(sender), 0)

    def test_a_stale_mark_stops_counting(self):
        sender = "5210000000003"
        key = receipts.INBOUND_KEY.format(sender)
        frappe.cache.delete_value(key)
        frappe.cache.hset(key, "fictional-old", 1.0)  # a worker that died long ago
        self.assertEqual(receipts.pending_messages_from(sender), 0)
        frappe.cache.delete_value(key)

    def test_all_message_and_status_atoms_are_retained(self):
        data = payload()
        value = data['entry'][0]['changes'][0]['value']
        value['messages'].append({**value['messages'][0], 'id': 'wamid.second'})
        value['statuses'] = [{'id': 'wamid.out', 'status': 'sent'}, {'id': 'wamid.out', 'status': 'read'}]
        scoped = signature.scope_payload(data, [account()], 'app-a')[0]
        events = list(webhook.receipt_events(scoped))
        self.assertEqual([e['event_type'] for e in events], ['message','message','status','status'])
        self.assertEqual(len(set(receipts.record_events(events))), 4)
        value['messages'].reverse()
        value['statuses'].reverse()
        self.assertEqual(set(receipts.record_events(list(webhook.receipt_events(scoped)))),
                         set(receipts.record_events(events)))

    def test_worker_accepts_frappe_unbound_request_proxy(self):
        with patch.object(receipts, '_lock', return_value=None), patch.object(frappe.db, 'rollback'):
            receipts.run_receipt('fictional')

    def test_worker_refuses_http_transaction_context(self):
        with patch.object(frappe, 'request', object()), patch.object(frappe.db, 'commit') as commit:
            with self.assertRaises(receipts.ReceiptError):
                receipts.run_receipt('fictional')
            commit.assert_not_called()

    def test_schema_unavailable_never_falls_back_to_volatile_ingest(self):
        with patch.object(receipts, 'ready', return_value=False), patch.object(frappe, 'get_doc') as insert:
            with self.assertRaises(receipts.ReceiptError):
                receipts.record_events([event()])
            insert.assert_not_called()




def system_time(seconds):
    return convert_utc_to_system_timezone(datetime.fromtimestamp(seconds, timezone.utc).replace(tzinfo=None)).replace(tzinfo=None)




class TestReceiptPipelineSql(unittest.TestCase):
    def setUp(self):
        self.point = "receipt_pipeline_" + uuid4().hex
        frappe.db.savepoint(self.point)
        self.addCleanup(frappe.db.rollback, save_point=self.point)
        self.addCleanup(frappe.set_user, frappe.session.user)
        self.callbacks = list(frappe.db.after_commit._functions)
        self.addCleanup(self.restore_callbacks)
        frappe.set_user("Administrator")
        self.now = int(time.time()) - 5
        self.peer = "52" + str(int(uuid4().hex[:12], 16))
        self.account = frappe.get_doc({"doctype": "WhatsApp Account", "account_name": "pipeline-" + uuid4().hex,
            "phone_id": "95" + str(int(uuid4().hex[:12], 16)), "app_id": "997701", "business_id": "997702",
            "status": "Active", "mode": "Live", "version": "v23.0", "url": "https://graph.facebook.com",
            "token": "fictional-unused", "app_secret": "fictional-pipeline-secret", "allow_auto_read_receipt": 0}).insert(ignore_permissions=True)
        self.conversation = control.get_or_create("WhatsApp", self.account.phone_id, self.peer)
        control.apply_control(self.conversation.name, "take", 1, uuid4().hex)
        self.enterContext(patch.object(frappe, "request", None))
        self.enterContext(patch.object(signature, "_accounts", return_value=[self.account]))
        self.transport = self.enterContext(patch("frappe_whatsapp.transport.raw", side_effect=AssertionError("No provider requests")))
        self.enterContext(patch("frappe_whatsapp.transport.api", side_effect=AssertionError("No provider sends")))
        self.enterContext(patch.object(frappe, "enqueue", side_effect=AssertionError("No volatile worker dispatch")))
        self.enterContext(patch.object(frappe, "sendmail", side_effect=AssertionError("No mail")))

    def restore_callbacks(self):
        frappe.db.after_commit._functions.clear()
        frappe.db.after_commit._functions.extend(self.callbacks)

    def seed_bot(self):
        frappe.db.set_value(control.DOCTYPE, self.conversation.name,
            {"control_state": "Bot", "bot_enabled": 1, "human_owner": None, "generation": 7,
             "modified": system_time(self.now - 60)}, update_modified=False)

    def message(self, mid=None, *, kind="text"):
        return {"id": mid or "wamid.inbound-" + uuid4().hex, "from": self.peer, "timestamp": str(self.now),
                "type": kind, kind: {"body": "Fictional customer reply"} if kind == "text" else {"id": "fictional-media"}}

    def status(self, mid, state="delivered"):
        return {"id": mid, "recipient_id": self.peer, "timestamp": str(self.now), "status": state}

    def admit(self, messages=(), statuses=()):
        value = {"messaging_product": "whatsapp", "metadata": {"phone_number_id": self.account.phone_id}}
        if messages:
            value["messages"] = list(messages)
        if statuses:
            value["statuses"] = list(statuses)
        body = json.dumps({"object": "whatsapp_business_account", "entry": [{"id": self.account.business_id,
            "changes": [{"field": "messages", "value": value}]}]}).encode()
        request = SimpleNamespace(method="POST", get_data=lambda: body,
            headers={"X-Hub-Signature-256": signature.expected_signature("fictional-pipeline-secret", body)})
        with patch.object(frappe, "request", request):
            return webhook.post()

    def run_worker(self, name):
        start = "pipeline_start_" + uuid4().hex
        claim = "pipeline_claim_" + uuid4().hex
        frappe.db.savepoint(start)
        phases, rolled_back = [], []
        real_rollback = frappe.db.rollback
        def checkpoint():
            if not phases:
                frappe.db.savepoint(claim)
            phases.append(frappe.db.get_value(receipts.DOCTYPE, name, "state"))
        def rollback(*args, **kwargs):
            if args or kwargs:
                return real_rollback(*args, **kwargs)
            rolled_back.append(True)
            return real_rollback(save_point=claim if phases else start)
        with patch.object(frappe.db, "commit", side_effect=checkpoint), patch.object(frappe.db, "rollback", side_effect=rollback):
            receipts.run_receipt(name)
        return frappe.get_doc(receipts.DOCTYPE, name), phases, rolled_back

    def native_intent(self, mid):
        name = outbox.queue_message(self.conversation.name, 2, uuid4().hex, {"type": "text", "text": "Frozen native reply"})["name"]
        with control.conversation_fence(self.conversation.name):
            doc = outbox._load(name)
            outbox._transition(doc, "Claimed", attempts=1, claim_token=uuid4().hex)
            outbox._transition(doc, "Submitting", submitted_at=system_time(self.now - 20))
            outbox._transition(doc, "Accepted", accepted_at=system_time(self.now - 19), provider_message_id=mid)
        return doc

    def legacy(self, mid, peer=None):
        doc = frappe.get_doc({"doctype": "WhatsApp Message", "name": "pipeline-legacy-" + uuid4().hex,
            "whatsapp_account": self.account.name, "type": "Outgoing", "to": peer or self.peer,
            "message_id": mid, "message": "Already sent legacy fixture", "message_type": "Manual", "content_type": "text",
            "status": "sent", "owner": "Administrator", "modified_by": "Administrator", "creation": now_datetime(),
            "modified": now_datetime(), "docstatus": 0, "idx": 0})
        doc.db_insert()  # Already-sent fixture only; never invoke outgoing transport.
        return doc

    def test_actual_worker_projects_inbound_and_holds_bot_in_one_completion(self):
        self.seed_bot()
        message = self.message()
        name = self.admit([message])[0]
        frappe.set_user("Guest")
        row, phases, rollback = self.run_worker(name)
        self.assertEqual((phases, rollback), (["Processing", "Processed"], []))
        self.assertEqual((row.state, row.reason_code, row.attempts), ("Processed", "customer_reply_held_bot", 1))
        self.assertIsNone(row.lease_until)
        self.conversation.reload()
        self.assertEqual((self.conversation.control_state, self.conversation.generation, self.conversation.bot_enabled), ("Human", 8, 0))
        doc = frappe.get_doc("WhatsApp Message", {"message_id": message["id"], "whatsapp_account": self.account.name})
        self.assertEqual((doc.type, doc.get("from"), doc.message), ("Incoming", self.peer, message["text"]["body"]))
        self.assertEqual(frappe.db.count(control.EVENT, {"source_receipt": name, "action": "customer_reply"}), 1)

    def test_domain_failure_rolls_back_hold_and_message_but_keeps_receipt_and_prior_work(self):
        self.seed_bot()
        message = self.message()
        name = self.admit([message])[0]
        raw = frappe.db.get_value(receipts.DOCTYPE, name, "payload")
        anchor = frappe.get_doc({"doctype": "ToDo", "description": "Earlier authorized request work"}).insert()
        original = webhook.process_change
        def fail_after_projection(scoped):
            original(scoped)
            raise receipts.ReceiptError("fixture_domain_failed")
        with patch.object(webhook, "process_change", side_effect=fail_after_projection):
            row, phases, rolled_back = self.run_worker(name)
        self.assertEqual(phases, ["Processing", "Failed"])
        self.assertEqual(rolled_back, [True])
        self.assertEqual((row.reason_code, row.payload), ("fixture_domain_failed", raw))
        self.assertTrue(row.next_attempt_at)
        self.assertTrue(frappe.db.exists("ToDo", anchor.name))
        self.assertFalse(frappe.db.exists("WhatsApp Message", {"message_id": message["id"]}))
        self.assertFalse(frappe.db.exists(control.EVENT, {"source_receipt": name}))
        self.conversation.reload()
        self.assertEqual((self.conversation.control_state, self.conversation.generation), ("Bot", 7))

    def test_native_only_delivery_satisfies_missing_legacy_row(self):
        mid = "wamid.native-" + uuid4().hex
        intent = self.native_intent(mid)
        name = self.admit(statuses=[self.status(mid)])[0]
        row, phases, rollback = self.run_worker(name)
        self.assertEqual((row.state, phases, rollback), ("Processed", ["Processing", "Processed"], []))
        intent.reload()
        self.assertEqual(intent.state, "Delivered")
        # No legacy row is needed; the transcript projection follows the same receipt.
        self.assertFalse(frappe.db.exists("WhatsApp Message", {"message_id": mid, "name": ["not like", "wa-native-%"]}))
        if "crm" in frappe.get_installed_apps():
            self.assertEqual(frappe.db.get_value("WhatsApp Message", {"message_id": mid}, "status"), "delivered")

    def test_missing_target_stays_failed_then_same_receipt_retries_after_native_target_exists(self):
        mid = "wamid.late-target-" + uuid4().hex
        name = self.admit(statuses=[self.status(mid)])[0]
        first, phases, rolled_back = self.run_worker(name)
        self.assertEqual((first.state, first.reason_code, first.attempts), ("Failed", "message_not_found", 1))
        self.assertEqual((phases, rolled_back), (["Processing", "Failed"], [True]))
        self.assertTrue(first.next_attempt_at)
        intent = self.native_intent(mid)
        frappe.db.set_value(receipts.DOCTYPE, name, "next_attempt_at", now_datetime() - timedelta(seconds=1), update_modified=False)
        second, phases, rolled_back = self.run_worker(name)
        self.assertEqual((second.state, second.attempts, phases, rolled_back), ("Processed", 2, ["Processing", "Processed"], []))
        self.assertEqual((first.event_key, first.payload_hash, first.payload), (second.event_key, second.payload_hash, second.payload))
        intent.reload()
        self.assertEqual(intent.state, "Delivered")

    def test_verified_recipient_updates_only_exact_legacy_row_and_native_intent(self):
        mid = "wamid.legacy-" + uuid4().hex
        intent = self.native_intent(mid)
        wrong = self.legacy(mid, self.peer + "1")
        correct = self.legacy(mid)
        name = self.admit(statuses=[self.status(mid)])[0]
        row, _, _ = self.run_worker(name)
        self.assertEqual(row.state, "Processed")
        wrong.reload()
        correct.reload()
        intent.reload()
        self.assertEqual((wrong.status, correct.status, intent.state), ("sent", "delivered", "Delivered"))

    def test_mexican_mobile_receipt_reaches_the_row_that_stored_the_dialled_number(self):
        # Meta reports 521 + the 10 national digits for a number a legacy send dialled as
        # 52 + the same 10. One accepted spelling left every such send on «Enviando…».
        dialled = "52" + str(int(uuid4().hex[:10], 16)).zfill(10)[-10:]
        mid = "wamid.mx-" + uuid4().hex
        row = self.legacy(mid, dialled)
        entry = {**self.status(mid), "recipient_id": "521" + dialled[2:]}
        receipt, phases, rolled_back = self.run_worker(self.admit(statuses=[entry])[0])
        self.assertEqual((receipt.state, phases, rolled_back), ("Processed", ["Processing", "Processed"], []))
        row.reload()
        self.assertEqual(row.status, "delivered")

    def test_another_national_number_is_not_folded_into_the_mexican_pair(self):
        dialled = "52" + str(int(uuid4().hex[:10], 16)).zfill(10)[-10:]
        mid = "wamid.mx-other-" + uuid4().hex
        row = self.legacy(mid, dialled)
        entry = {**self.status(mid), "recipient_id": "521" + str(int(dialled[2:]) + 1).zfill(10)[-10:]}
        receipt, _, _ = self.run_worker(self.admit(statuses=[entry])[0])
        self.assertEqual((receipt.state, receipt.reason_code), ("Failed", "message_not_found"))
        row.reload()
        self.assertEqual(row.status, "sent")

    def test_wrong_peer_legacy_row_cannot_satisfy_missing_native_target(self):
        mid = "wamid.wrong-peer-" + uuid4().hex
        wrong = self.legacy(mid, self.peer + "1")
        name = self.admit(statuses=[self.status(mid)])[0]
        row, _, _ = self.run_worker(name)
        self.assertEqual((row.state, row.reason_code), ("Failed", "message_not_found"))
        wrong.reload()
        self.assertEqual(wrong.status, "sent")

    def test_legacy_failure_rolls_back_native_delivery_in_the_same_worker(self):
        mid = "wamid.atomic-status-" + uuid4().hex
        intent = self.native_intent(mid)
        legacy = self.legacy(mid)
        name = self.admit(statuses=[self.status(mid)])[0]
        original = webhook._apply_message_status
        def fail_after_both(entry, accounts):
            original(entry, accounts)
            raise receipts.ReceiptError("fixture_legacy_failed")
        with patch.object(webhook, "_apply_message_status", side_effect=fail_after_both):
            row, _, rolled_back = self.run_worker(name)
        self.assertEqual((row.state, row.reason_code, rolled_back), ("Failed", "fixture_legacy_failed", [True]))
        legacy.reload()
        intent.reload()
        self.assertEqual((legacy.status, intent.state), ("sent", "Accepted"))
        self.assertIsNone(intent.delivered_at)

    def test_full_batch_retains_every_atom_across_independent_domain_failures(self):
        mid = "wamid.batch-native-" + uuid4().hex
        intent = self.native_intent(mid)
        self.seed_bot()
        text, media = self.message(), self.message(kind="image")
        statuses = [self.status(mid), self.status("wamid.batch-missing-" + uuid4().hex)]
        names = self.admit([text, media], statuses)
        self.assertEqual(len(names), 4)
        rows = {frappe.db.get_value(receipts.DOCTYPE, name, "event_id"): name for name in names}
        raw = {name: frappe.db.get_value(receipts.DOCTYPE, name, "payload") for name in names}
        text_row, _, _ = self.run_worker(rows[text["id"]])
        media_row, _, _ = self.run_worker(rows[media["id"]])
        status_rows = [self.run_worker(rows[receipts.digest([entry["id"], entry["status"], entry["timestamp"]])])[0] for entry in statuses]
        self.assertEqual((text_row.state, media_row.state, media_row.reason_code), ("Processed", "Failed", "media_fetch_failed"))
        self.assertEqual([row.state for row in status_rows], ["Processed", "Failed"])
        self.assertEqual(status_rows[1].reason_code, "message_not_found")
        self.assertTrue(frappe.db.exists("WhatsApp Message", {"message_id": text["id"]}))
        self.assertFalse(frappe.db.exists("WhatsApp Message", {"message_id": media["id"]}))
        for name, body in raw.items():
            self.assertEqual(frappe.db.get_value(receipts.DOCTYPE, name, "payload"), body)
        self.assertEqual(frappe.db.count(receipts.DOCTYPE, {"name": ["in", names]}), 4)
        intent.reload()
        self.assertEqual(intent.state, "Delivered")

    def test_processed_redelivery_preserves_one_projection_and_does_not_consume_again(self):
        self.seed_bot()
        message = self.message()
        name = self.admit([message])[0]
        self.run_worker(name)
        self.assertEqual(self.admit([message]), [name])
        with patch.object(receipts, "_consumer", wraps=receipts._consumer) as consume:
            row, phases, _ = self.run_worker(name)
            consume.assert_not_called()
        self.assertEqual((row.state, row.attempts, phases), ("Processed", 1, []))
        self.assertEqual(frappe.db.count("WhatsApp Message", {"message_id": message["id"], "whatsapp_account": self.account.name}), 1)




def _account__demo_inbound(name: str, mode: str, phone_id: str) -> str:
	if frappe.db.exists("WhatsApp Account", name):
		frappe.delete_doc("WhatsApp Account", name, force=1, ignore_permissions=True)
	doc = frappe.get_doc({
	 "doctype": "WhatsApp Account",
	 "account_name": name,
	 "status": "Active",
	 "mode": mode,
	 "token": "test-token",
	 "url": "https://graph.facebook.com",
	 "version": "v19.0",
	 "phone_id": phone_id,
	 "business_id": f"biz-{phone_id}",
	 "app_id": f"app-{phone_id}",
	})
	doc.flags.ignore_mandatory = True
	doc.insert(ignore_permissions=True)
	frappe.db.commit()
	return doc.name




class TestDemoInbound(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		frappe.set_user("Administrator")
		cls.demo_acc = _account__demo_inbound(_DEMO, transport.MODE_DEMO, "demo-phone-9001")
		cls.live_acc = _account__demo_inbound(_LIVE, transport.MODE_LIVE, "live-phone-9002")

	@classmethod
	def tearDownClass(cls):
		for n in (cls.demo_acc, cls.live_acc):
			if frappe.db.exists("WhatsApp Account", n):
				frappe.delete_doc("WhatsApp Account", n, force=1, ignore_permissions=True)
		frappe.db.commit()

	def _cleanup_message(self, message_id):
		name = frappe.db.get_value("WhatsApp Message", {"message_id": message_id})
		if name:
			frappe.delete_doc("WhatsApp Message", name, force=1, ignore_permissions=True)

 # --- the safety property -------------------------------------------------

	def test_refuses_on_live_account(self):
		"""The whole reason this module can be shipped at all."""
		before = frappe.db.count("WhatsApp Message")
		with self.assertRaises(frappe.ValidationError):
			demo.simulate_inbound_text(self.live_acc, _FROM, "no deberia entrar")
		self.assertEqual(
		 frappe.db.count("WhatsApp Message"), before,
		 "a refused simulation must not create any message",
		)

	def test_refuses_unknown_account(self):
		with self.assertRaises(frappe.ValidationError):
			demo.simulate_inbound_text("NO-SUCH-ACCOUNT", _FROM, "hola")

	def test_simulation_never_touches_meta(self):
		out = None
		with patch.object(transport, "make_post_request") as mp, \
   patch.object(transport, "make_request") as mr, \
   patch.object(transport.requests, "request") as rq:
			out = demo.simulate_inbound_text(self.demo_acc, _FROM, "sin red")
			mp.assert_not_called()
			mr.assert_not_called()
			rq.assert_not_called()
		self.addCleanup(self._cleanup_message, out["message_id"])

 # --- it actually ingests -------------------------------------------------

	def test_inbound_text_creates_incoming_message_on_right_account(self):
		out = demo.simulate_inbound_text(
		 self.demo_acc, _FROM, "mi pantalla no enciende", profile_name="Juan"
		)
		self.addCleanup(self._cleanup_message, out["message_id"])
		name = frappe.db.get_value("WhatsApp Message", {"message_id": out["message_id"]})
		self.assertTrue(name, "simulated inbound produced no WhatsApp Message")
		doc = frappe.get_doc("WhatsApp Message", name)
		self.assertEqual(doc.type, "Incoming")
		self.assertEqual(doc.message, "mi pantalla no enciende")
		self.assertEqual(doc.get("from"), _FROM)
		# Routed by metadata.phone_number_id, exactly as a real callback is —
		# this is what proves the envelope reaches the right account on a
		# multi-account site rather than the default one.
		self.assertEqual(doc.whatsapp_account, self.demo_acc)

	def test_inbound_is_marked_demo(self):
		"""Inbound was the gap: the old stamp lived in notify(), which only
		runs outbound, so a simulated conversation looked real from the
		receiving side."""
		out = demo.simulate_inbound_text(self.demo_acc, _FROM, "marcado?")
		self.addCleanup(self._cleanup_message, out["message_id"])
		name = frappe.db.get_value("WhatsApp Message", {"message_id": out["message_id"]})
		self.assertEqual(frappe.db.get_value("WhatsApp Message", name, "is_demo"), 1)

	def test_form_dict_is_restored(self):
		"""_dispatch swaps frappe.local.form_dict; the rest of the request
		still needs the original back, including after a failure."""
		sentinel = frappe._dict({"sentinel": "keep-me"})
		frappe.local.form_dict = sentinel
		out = demo.simulate_inbound_text(self.demo_acc, _FROM, "restaurar")
		self.addCleanup(self._cleanup_message, out["message_id"])
		self.assertEqual(frappe.local.form_dict.get("sentinel"), "keep-me")

	def test_form_dict_restored_even_when_handler_raises(self):
		sentinel = frappe._dict({"sentinel": "keep-me-too"})
		frappe.local.form_dict = sentinel
		from frappe_whatsapp.utils import webhook

		with patch.object(webhook, "process_change", side_effect=RuntimeError("boom")):
			with self.assertRaises(RuntimeError):
				demo.simulate_inbound_text(self.demo_acc, _FROM, "explota")
		self.assertEqual(frappe.local.form_dict.get("sentinel"), "keep-me-too")

	def test_rejects_empty_body(self):
		with self.assertRaises(frappe.ValidationError):
			demo.simulate_inbound_text(self.demo_acc, _FROM, "   ")

	def test_delivery_status_rejects_unknown_status(self):
		with self.assertRaises(frappe.ValidationError):
			demo.simulate_delivery_status(self.demo_acc, "wamid.x", "teleported")

	def test_conversation_script_creates_both_directions(self):
		script = json.dumps([
		 {"direction": "in", "body": "hola, mi bocina falla"},
		 {"direction": "out", "body": "claro, traelo al taller"},
		 {"direction": "in", "body": "voy en camino"},
		])
		out = demo.simulate_conversation(self.demo_acc, _FROM, script)
		self.assertEqual(out["steps"], 3)
		created = out["messages"]
		self.assertEqual([m["direction"] for m in created], ["in", "out", "in"])
		for m in created:
			if m["direction"] == "in":
				self.addCleanup(self._cleanup_message, m["message_id"])
			else:
				self.addCleanup(
				 frappe.delete_doc, "WhatsApp Message", m["name"],
				 force=1, ignore_permissions=True,
				)
  # The outbound leg goes through the normal send path, so it must be
  # suppressed and marked like any other demo send — no special-casing.
		out_name = next(m["name"] for m in created if m["direction"] == "out")
		self.assertEqual(frappe.db.get_value("WhatsApp Message", out_name, "is_demo"), 1)

 # --- authorization + cross-account containment ---------------------------

	def test_requires_system_manager(self):
		"""Every entry point was a bare @frappe.whitelist(), so any authenticated
		user — including a portal Website User — could drive the simulator."""
		victim = "demo-sim-lowpriv@example.com"
		if not frappe.db.exists("User", victim):
			u = frappe.get_doc({
			 "doctype": "User", "email": victim, "first_name": "LowPriv",
			 "send_welcome_email": 0, "user_type": "Website User",
			})
			u.flags.ignore_permissions = True
			u.insert(ignore_permissions=True)
			frappe.db.commit()
		self.addCleanup(frappe.set_user, "Administrator")
		frappe.set_user(victim)
		with self.assertRaises(frappe.PermissionError):
			demo.simulate_inbound_text(self.demo_acc, _FROM, "deberia rebotar")

	def test_delivery_status_refuses_another_account(self):
		"""The Demo guard alone was NOT enough here: a status envelope carries no
		`messages`, so webhook.post() routes to update_message_status, which
		resolves the target by message_id ALONE with no account filter. Passing a
		LIVE account's wamid rewrote that real message's status."""
		frappe.set_user("Administrator")
		live_msg = frappe.get_doc({
		 "doctype": "WhatsApp Message",
		 "type": "Incoming",
		 "from": "5215551234567",
		 "message": "mensaje real de cliente",
		 "message_id": "wamid.REAL-CUSTOMER-MSG",
		 "content_type": "text",
		 "whatsapp_account": self.live_acc,
		 "status": "delivered",
		})
		live_msg.flags.ignore_permissions = True
		live_msg.insert(ignore_permissions=True)
		frappe.db.commit()
		self.addCleanup(
		 frappe.delete_doc, "WhatsApp Message", live_msg.name,
		 force=1, ignore_permissions=True,
		)

		with self.assertRaises(frappe.ValidationError):
			demo.simulate_delivery_status(
			 self.demo_acc, "wamid.REAL-CUSTOMER-MSG", "failed"
			)
		self.assertEqual(
		 frappe.db.get_value("WhatsApp Message", live_msg.name, "status"),
		 "delivered",
		 "a real customer message must not be rewritten by the simulator",
		)

	def test_rejects_account_without_phone_id(self):
		"""Without a phone_id the webhook drops the message but the caller still
		got {"simulated": True} — success reported, empty thread shown."""
		frappe.set_user("Administrator")
		name = _account__demo_inbound("DEMO-TEST-NOPHONE", transport.MODE_DEMO, "")
		self.addCleanup(
		 frappe.delete_doc, "WhatsApp Account", name, force=1, ignore_permissions=True
		)
		frappe.db.set_value("WhatsApp Account", name, "phone_id", "")
		frappe.clear_document_cache("WhatsApp Account", name)
		with self.assertRaises(frappe.ValidationError):
			demo.simulate_inbound_text(name, _FROM, "sin phone id")

	def test_conversation_script_is_capped(self):
		frappe.set_user("Administrator")
		huge = json.dumps([{"direction": "in", "body": f"m{i}"} for i in range(500)])
		with self.assertRaises(frappe.ValidationError):
			demo.simulate_conversation(self.demo_acc, _FROM, huge)

	def test_conversation_rejects_bad_script(self):
		with self.assertRaises(frappe.ValidationError):
			demo.simulate_conversation(self.demo_acc, _FROM, "not json at all")




def _message():
	name = "wa-privacy-" + uuid4().hex[:12]
	frappe.get_doc(
	 {
	  "doctype": "WhatsApp Message",
	  "name": name,
	  "type": "Incoming",
	  "from": "5215550000000",
	  "message_id": "wamid." + name,
	  "content_type": "document",
	  "message": "",
	  "owner": "Administrator",
	  "modified_by": "Administrator",
	  "creation": frappe.utils.now_datetime(),
	  "modified": frappe.utils.now_datetime(),
	  "docstatus": 0,
	  "idx": 0,
	 }
	).db_insert()
	return name




def _public_file(content: bytes, **attached) -> "frappe.Document":
	return frappe.get_doc(
	 {"doctype": "File", "file_name": "cliente-" + uuid4().hex[:6] + ".txt", "content": content,
	  "is_private": 0, **attached}
	).insert(ignore_permissions=True)




def _whatsapp_file(content: bytes):
	msg = _message()
	file = _public_file(
	 content, attached_to_doctype="WhatsApp Message", attached_to_name=msg, attached_to_field="attach"
	)
	frappe.db.set_value("WhatsApp Message", msg, "attach", file.file_url, update_modified=False)
	return msg, file




def _disk(url: str) -> str:
	if url.startswith("/private/files/"):
		return frappe.get_site_path("private", "files", url.rsplit("/", 1)[-1])
	return frappe.get_site_path("public", "files", url.rsplit("/", 1)[-1])




class TestPrivateInboundMediaMigration(IntegrationTestCase__private_inbound_media):
	def setUp(self):
		frappe.set_user("Administrator")
		self.mine: set[str] = set()
		real = migration._candidates
		self.enterContext(
		 patch.object(migration, "_candidates", lambda: [r for r in real() if r.name in self.mine])
		)
		# apply() commits per file; keep the test transaction intact.
		self.enterContext(patch.object(frappe.db, "commit"))
		self.addCleanup(frappe.db.rollback)

	def track(self, file):
		self.mine.add(file.name)
		return file

	def test_report_is_read_only_and_plans_a_move(self):
		msg, file = _whatsapp_file(b"fictional INE " + uuid4().hex.encode())
		self.track(file)
		report = migration.report()
		self.assertTrue(report["dry_run"])
		self.assertEqual(report["public_whatsapp_files"], 1)
		self.assertEqual(report["actions"], {"move": 1})
		self.assertEqual(frappe.db.get_value("File", file.name, "is_private"), 0)
		self.assertTrue(os.path.exists(_disk(file.file_url)))

	def test_apply_waits_for_d5(self):
		with self.assertRaises(frappe.ValidationError):
			migration.apply()
		with self.assertRaises(frappe.ValidationError):
			migration.apply(confirm="yes")

	def test_apply_moves_bytes_and_rewrites_every_live_referrer(self):
		content = b"fictional factura " + uuid4().hex.encode()
		msg, file = _whatsapp_file(content)
		self.track(file)
		old_url = file.file_url
		comment = frappe.get_doc(
		 {"doctype": "Comment", "comment_type": "Comment", "reference_doctype": "WhatsApp Message",
		  "reference_name": msg, "content": f'<a href="{old_url}">factura</a>'}
		).insert(ignore_permissions=True)

		# Frappe also adds an "Attachment" comment carrying the URL: a live referrer too.
		self.assertGreaterEqual(migration.report()["referrers_by_field"].get("Comment.content"), 1)
		result = migration.apply(confirm="D5")

		self.assertEqual(result["move"], 1)
		new_url = frappe.db.get_value("File", file.name, "file_url")
		self.assertTrue(new_url.startswith("/private/files/"), new_url)
		self.assertEqual(frappe.db.get_value("File", file.name, "is_private"), 1)
		self.assertFalse(os.path.exists(_disk(old_url)))
		self.assertTrue(os.path.exists(_disk(new_url)))
		self.assertEqual(frappe.db.get_value("WhatsApp Message", msg, "attach"), new_url)
		self.assertIn(new_url, frappe.db.get_value("Comment", comment.name, "content"))
		self.assertNotIn(f'"{old_url}"', frappe.db.get_value("Comment", comment.name, "content"))
		self.assertEqual(frappe.get_doc("File", file.name).get_content(encodings=[]), content)

	def test_shared_bytes_get_a_private_copy_and_the_other_row_stays_public(self):
		content = b"fictional shared photo " + uuid4().hex.encode()
		product = _public_file(content)  # e.g. a product photo with the same bytes
		msg, file = _whatsapp_file(content)
		self.track(file)
		self.assertEqual(product.file_url, file.file_url)  # Frappe deduped the bytes

		self.assertEqual(migration.report()["actions"], {"copy": 1})
		migration.apply(confirm="D5")

		new_url = frappe.db.get_value("File", file.name, "file_url")
		self.assertTrue(new_url.startswith("/private/files/"))
		self.assertEqual(frappe.db.get_value("WhatsApp Message", msg, "attach"), new_url)
		self.assertEqual(frappe.db.get_value("File", product.name, "file_url"), product.file_url)
		self.assertEqual(frappe.db.get_value("File", product.name, "is_private"), 0)
		self.assertTrue(os.path.exists(_disk(product.file_url)))
		self.assertTrue(os.path.exists(_disk(new_url)))

	def test_missing_bytes_are_reported_and_left_alone(self):
		msg, file = _whatsapp_file(b"fictional lost " + uuid4().hex.encode())
		self.track(file)
		os.remove(_disk(file.file_url))
		report = migration.report()
		self.assertEqual(report["missing_on_disk"], [file.name])
		self.assertEqual(migration.apply(confirm="D5")["missing"], 1)
		self.assertEqual(frappe.db.get_value("File", file.name, "is_private"), 0)




def echo(mid="wamid.fictional-echo", **values):
    return {"from": "15555550100", "to": "15555550200", "id": mid,
            "timestamp": "1788990000", "type": "text", "text": {"body": "External app response"}, **values}




def echo_payload(*echoes, phone="phone-a", business="waba-a"):
    return {"object": "whatsapp_business_account", "entry": [{"id": business, "changes": [{
        "field": "smb_message_echoes", "value": {"messaging_product": "whatsapp",
        "metadata": {"phone_number_id": phone, "display_phone_number": "+1 (555) 555-0100"},
        "message_echoes": list(echoes) if echoes else [echo()]},
    }]}]}




class TestCoexistenceSql(unittest.TestCase):
    def setUp(self):
        import uuid
        self.suffix = uuid.uuid4().hex
        self.point = "coexistence_test_" + self.suffix
        frappe.db.savepoint(self.point)
        self.addCleanup(frappe.db.rollback, save_point=self.point)
        self.addCleanup(frappe.set_user, frappe.session.user)
        frappe.set_user("Administrator")
        self.account = self._account(str(int(self.suffix[:14], 16)))
        self.peer = "15555550200"
        self.scopes_patch = patch.object(signature, "_accounts", return_value=[self.account])
        self.scopes_patch.start()
        self.addCleanup(self.scopes_patch.stop)
        self.request_patch = patch.object(frappe, "request", None)
        self.request_patch.start()
        self.addCleanup(self.request_patch.stop)
        from frappe_whatsapp import transport
        self.original_send = WhatsAppMessage.send_outgoing
        self.blockers = []
        for owner, attr in ((transport, "api"), (transport, "raw"), (WhatsAppMessage, "send_outgoing"),
                            (WhatsAppMessage, "create_whatsapp_profile"), (WhatsAppMessage, "update_profile_name")):
            blocker = patch.object(owner, attr, side_effect=AssertionError("projection invoked transport/profile path"))
            self.blockers.append(blocker.start())
            self.addCleanup(blocker.stop)
        self.send_patch = self.blockers[2]

    def _account(self, phone):
        return frappe.get_doc({
            "doctype": "WhatsApp Account", "account_name": "coexistence-" + phone,
            "phone_id": phone, "business_id": "999001", "app_id": "999002",
            "status": "Active", "mode": "Live", "url": "https://graph.facebook.com",
            "version": "v25.0", "token": "fictional-unused", "app_secret": "fictional-secret",
            "webhook_verify_token": "coexistence-verify-" + phone,
        }).insert(ignore_permissions=True)

    def receipt(self, message=None, field="smb_message_echoes"):
        data = echo_payload(message or echo("wamid." + self.suffix), phone=self.account.phone_id,
                            business=self.account.business_id)
        change = data["entry"][0]["changes"][0]
        if field != "smb_message_echoes":
            change["field"] = field
            change["value"].pop("message_echoes")
            change["value"][field] = [{"fictional": "raw provider shape retained only"}]
        scoped = signature.scope_payload(data, [self.account], self.account.app_id)[0]
        event = list(webhook.receipt_events(scoped))[0]
        name = receipts.record_events([event])[0]
        frappe.db.set_value(receipts.DOCTYPE, name, "state", "Processing", update_modified=False)
        return frappe.get_doc(receipts.DOCTYPE, name), scoped

    def consume(self, receipt):
        prior = frappe.flags.get("meta_webhook_receipt")
        frappe.flags.meta_webhook_receipt = receipt.name
        try:
            return webhook.consume_receipt(receipt)
        finally:
            frappe.flags.meta_webhook_receipt = prior

    def conversation(self, bot=False):
        from crm.api.conversations import get_or_create
        doc = get_or_create("WhatsApp", self.account.phone_id, self.peer)
        if bot:
            frappe.db.set_value("CRM Conversation", doc.name,
                {"control_state": "Bot", "bot_enabled": 1, "generation": 7}, update_modified=False)
            doc.reload()
        return doc

    def local_message(self, mid, *, peer=None, account=None, name=None):
        from frappe.utils import now_datetime
        doc = frappe.get_doc({
            "doctype": "WhatsApp Message", "name": name or "local-" + frappe.generate_hash(length=20),
            "type": "Outgoing", "to": peer or self.peer, "whatsapp_account": account or self.account.name,
            "message_id": mid, "message": "Already sent by local Cloud path", "message_type": "Manual",
            "content_type": "text", "status": "sent", "docstatus": 0, "idx": 0,
            "owner": "Administrator", "modified_by": "Administrator", "creation": now_datetime(), "modified": now_datetime(),
        })
        doc.db_insert()  # Explicit test fixture, never the production projection seam.
        return doc

    def test_guest_projection_preserves_text_and_holds_bot_without_transport_or_identity_merges(self):
        conversation = self.conversation(bot=True)
        before_profiles = frappe.db.count("WhatsApp Profiles")
        receipt, scoped = self.receipt(echo("wamid." + self.suffix, text={"body": '<script>alert(1)</script>\nHuman response'}))
        frappe.set_user("Guest")
        with patch("crm.api.whatsapp_routing.resolve_reference_for_number", side_effect=AssertionError("global phone lookup")):
            result = self.consume(receipt)
        message = frappe.get_doc("WhatsApp Message", coexistence.projection_name(receipt, scoped.change["value"]["message_echoes"][0]))
        self.assertEqual(result, {"state": "Processed", "reason_code": "external_echo_projected"})
        self.assertEqual((message.type, message.get("from"), message.to, message.whatsapp_account),
                         ("Outgoing", "15555550100", self.peer, self.account.name))
        self.assertIn("&lt;script&gt;", message.message)
        self.assertNotIn("<script>", message.message)
        self.assertIn("<br>Human response", message.message)
        self.assertEqual(message.owner, "Guest")
        self.assertFalse(frappe.has_permission("WhatsApp Message", "create", user="Guest"))
        self.assertFalse(frappe.has_permission(receipts.DOCTYPE, "read", doc=receipt, user="Guest"))
        self.assertEqual(message.external_receipt, receipt.name)
        self.assertTrue(message.external_sent_at)
        self.assertFalse(message.reference_name)
        self.assertFalse(message.profile_name)
        self.assertEqual(frappe.db.count("WhatsApp Profiles"), before_profiles)
        conversation.reload()
        self.assertEqual((conversation.control_state, conversation.generation, conversation.bot_enabled), ("Human", 8, 0))
        for blocker in self.blockers:
            blocker.assert_not_called()

    def test_media_metadata_is_stored_without_fetch_or_full_receipt_duplication(self):
        message = echo("wamid." + self.suffix, type="image", image={"id": "fictional-media",
            "mime_type": "image/jpeg", "sha256": "fictional-hash", "caption": "<b>caption</b>",
            "url": "https://example.invalid/never-fetch", "extra_raw": "only-in-receipt"})
        receipt, _ = self.receipt(message)
        self.consume(receipt)
        projected = frappe.get_doc("WhatsApp Message", coexistence.projection_name(receipt, message))
        self.assertEqual(json.loads(projected.external_media), {
            "id": "fictional-media", "mime_type": "image/jpeg", "sha256": "fictional-hash"})
        self.assertEqual(projected.message, "&lt;b&gt;caption&lt;/b&gt;")
        self.assertFalse(projected.attach)
        self.assertNotIn("only-in-receipt", projected.external_media)
        for blocker in self.blockers:
            blocker.assert_not_called()

    def test_replay_preserves_one_projection_and_one_control_generation(self):
        conversation = self.conversation(bot=True)
        receipt, scoped = self.receipt()
        first = self.consume(receipt)
        conversation.reload()
        generation = conversation.generation
        with patch.dict(frappe.flags, {"meta_webhook_replay": True}):
            self.assertEqual(self.consume(receipt), first)
        conversation.reload()
        self.assertEqual(conversation.generation, generation)
        name = coexistence.projection_name(receipt, scoped.change["value"]["message_echoes"][0])
        self.assertEqual(frappe.db.count("WhatsApp Message", {"name": name}), 1)

    def test_retry_flag_does_not_skip_first_conservative_hold(self):
        conversation = self.conversation(bot=True)
        receipt, _ = self.receipt()
        with patch.dict(frappe.flags, {"meta_webhook_replay": True}):
            self.consume(receipt)
        conversation.reload()
        self.assertEqual((conversation.control_state, conversation.generation, conversation.bot_enabled), ("Human", 8, 0))

    def test_exact_local_cloud_echo_is_correlated_without_duplicate_or_human_hold(self):
        conversation = self.conversation(bot=True)
        mid = "wamid." + self.suffix
        local = self.local_message(mid)
        receipt, _ = self.receipt(echo(mid))
        result = self.consume(receipt)
        self.assertEqual(result["reason_code"], "own_cloud_echo_correlated")
        self.assertEqual(frappe.db.count("WhatsApp Message", {"whatsapp_account": self.account.name, "message_id": mid}), 1)
        local.reload()
        self.assertFalse(local.external_receipt)
        self.assertEqual(local.message, "Already sent by local Cloud path")
        conversation.reload()
        self.assertEqual((conversation.control_state, conversation.generation, conversation.bot_enabled), ("Bot", 7, 1))

    def test_app_id_same_but_wrong_account_or_peer_is_not_own_echo(self):
        conversation = self.conversation(bot=True)
        mid = "wamid." + self.suffix
        other = self._account(self.account.phone_id + "1")
        self.local_message(mid, account=other.name)
        self.local_message(mid, peer="15555550999")
        receipt, _ = self.receipt(echo(mid))
        self.assertEqual(self.consume(receipt)["reason_code"], "external_echo_projected")
        conversation.reload()
        self.assertEqual(conversation.control_state, "Human")

    def test_ambiguous_local_matches_hold_human_and_do_not_modify_either_local_row(self):
        conversation = self.conversation(bot=True)
        mid = "wamid." + self.suffix
        locals_ = [self.local_message(mid), self.local_message(mid)]
        receipt, _ = self.receipt(echo(mid))
        result = self.consume(receipt)
        self.assertEqual(result["reason_code"], "echo_correlation_ambiguous")
        self.assertEqual(frappe.db.count("WhatsApp Message", {"whatsapp_account": self.account.name, "message_id": mid}), 3)
        for doc in locals_:
            doc.reload()
            self.assertFalse(doc.external_receipt)
            self.assertEqual(doc.message, "Already sent by local Cloud path")
        conversation.reload()
        self.assertEqual((conversation.control_state, conversation.bot_enabled), ("Human", 0))

    def test_deterministic_name_collision_does_not_overwrite_unrelated_row(self):
        receipt, scoped = self.receipt()
        message = scoped.change["value"]["message_echoes"][0]
        existing = self.local_message("wamid.other", name=coexistence.projection_name(receipt, message))
        with self.assertRaisesRegex(receipts.ReceiptError, "external_projection_collision"):
            self.consume(receipt)
        existing.reload()
        self.assertEqual(existing.message_id, "wamid.other")

    def test_duplicate_projection_uses_savepoint_and_preserves_prior_caller_work(self):
        receipt, scoped = self.receipt()
        self.consume(receipt)
        message = scoped.change["value"]["message_echoes"][0]
        name = coexistence.projection_name(receipt, message)
        prior = self.local_message("wamid.prior-" + self.suffix)
        with patch.object(coexistence, "_matching_projection", side_effect=[None, name]), \
             patch.object(frappe.db, "rollback", wraps=frappe.db.rollback) as rollback:
            self.assertEqual(coexistence._insert_projection(receipt, self.account, message), name)
        self.assertEqual(rollback.call_count, 1)
        self.assertTrue(rollback.call_args.kwargs.get("save_point"))
        self.assertTrue(frappe.db.exists("WhatsApp Message", prior.name))

    def test_callback_failure_propagates_without_helper_transaction_rollback(self):
        receipt, _ = self.receipt()
        prior = self.local_message("wamid.prior-" + self.suffix)
        with patch.object(coexistence, "_conversation_control", side_effect=receipts.ReceiptError("control_failed")), \
             patch.object(frappe.db, "rollback") as rollback:
            with self.assertRaisesRegex(receipts.ReceiptError, "control_failed"):
                self.consume(receipt)
        rollback.assert_not_called()
        self.assertTrue(frappe.db.exists("WhatsApp Message", prior.name))

    def test_missing_crm_preserves_projection_and_reports_unapplied_control(self):
        receipt, scoped = self.receipt()
        with patch.object(coexistence, "_conversation_service", return_value=None):
            result = self.consume(receipt)
        self.assertEqual(result["reason_code"], "conversation_control_unavailable")
        self.assertTrue(frappe.db.exists("WhatsApp Message", coexistence.projection_name(receipt, scoped.change["value"]["message_echoes"][0])))

    def test_missing_crm_app_is_detected_before_any_control_schema_query(self):
        with patch.object(frappe, "get_installed_apps", return_value=["frappe", "frappe_whatsapp"]), \
             patch.object(frappe.db, "exists") as exists:
            self.assertIsNone(coexistence._conversation_service())
        exists.assert_not_called()

    def test_unmigrated_crm_control_schema_is_explicitly_unavailable(self):
        with patch.object(frappe, "get_installed_apps", return_value=["frappe", "frappe_whatsapp", "crm"]), \
             patch.object(frappe.db, "exists", return_value=False):
            self.assertIsNone(coexistence._conversation_service())

    def test_unknown_echo_type_is_retained_unsupported_but_cannot_leave_bot_enabled(self):
        conversation = self.conversation(bot=True)
        receipt, _ = self.receipt(echo("wamid." + self.suffix, type="sticker", sticker={"id": "media"}))
        self.assertEqual(self.consume(receipt), {"state": "Ignored", "reason_code": "echo_type_unsupported"})
        self.assertEqual(frappe.db.count("WhatsApp Message", {"external_receipt": receipt.name}), 0)
        conversation.reload()
        self.assertEqual((conversation.control_state, conversation.bot_enabled), ("Human", 0))

    def test_history_and_state_sync_are_retained_without_projection_or_control(self):
        conversation = self.conversation(bot=True)
        for field in ("history", "smb_app_state_sync"):
            receipt, _ = self.receipt(field=field)
            self.assertEqual(self.consume(receipt), {"state": "Ignored", "reason_code": "coexistence_sync_unsupported"})
            self.assertEqual(frappe.db.count("WhatsApp Message", {"external_receipt": receipt.name}), 0)
        conversation.reload()
        self.assertEqual((conversation.control_state, conversation.generation), ("Bot", 7))

    def test_forged_public_marker_and_private_seam_token_are_rejected(self):
        self.assertNotIn(WhatsAppMessage._insert_external_projection, frappe.whitelisted)
        forged = frappe.get_doc({"doctype": "WhatsApp Message", "type": "Outgoing", "to": self.peer,
            "message": "Never send", "content_type": "text", "whatsapp_account": self.account.name,
            "external_receipt": "forged"})
        forged.flags.coexistence_projection = True
        with self.assertRaises(frappe.ValidationError):
            forged.insert(ignore_permissions=True)
        with self.assertRaisesRegex(receipts.ReceiptError, "external_projection_forbidden"):
            forged._insert_external_projection(True)
        for blocker in self.blockers:
            blocker.assert_not_called()

    def test_cleared_in_memory_origin_cannot_resend_or_rewrite_persisted_external_row(self):
        receipt, scoped = self.receipt()
        self.consume(receipt)
        doc = frappe.get_doc("WhatsApp Message", coexistence.projection_name(receipt, scoped.change["value"]["message_echoes"][0]))
        for field in coexistence._EXTERNAL_FIELDS:
            doc.set(field, None)
        doc.__islocal = 1  # Generic caller flags cannot hide the persisted row.
        with self.assertRaises(frappe.ValidationError):
            self.original_send(doc)
        with self.assertRaises(frappe.ValidationError):
            doc.save(ignore_permissions=True)
        with self.assertRaises(frappe.ValidationError):
            doc.before_rename(doc.name, "renamed", False)

    def test_forged_scoped_body_or_receipt_identity_cannot_project(self):
        receipt, scoped = self.receipt()
        altered = copy.deepcopy(scoped.change)
        altered["value"]["message_echoes"][0]["text"]["body"] = "changed after receipt"
        forged = signature.ScopedChange(scoped.business_id, scoped.app_id, scoped.accounts, altered)
        with patch.dict(frappe.flags, {"meta_webhook_receipt": receipt.name}):
            with self.assertRaisesRegex(receipts.ReceiptError, "coexistence_receipt_mismatch"):
                coexistence.consume_echo(receipt, forged)
        receipt.account_id = "foreign"
        with self.assertRaisesRegex(receipts.ReceiptError, "coexistence_receipt_mismatch"):
            self.consume(receipt)




class TestCustomerActivity(unittest.TestCase):
    def setUp(self):
        self.account, self.peer = "910001", "5215550100999"
        self.message = {"id": "wamid.customer", "from": self.peer, "timestamp": "1788980400", "type": "text", "text": {"body": "raw receipt only"}}
        self.change = {"field": "messages", "value": {"messaging_product": "whatsapp", "metadata": {"phone_number_id": self.account}, "messages": [self.message]}}
        self.make_receipt()
        self.enterContext(patch.object(frappe, "request", None))
        self.enterContext(patch.object(frappe, "flags", frappe._dict(meta_webhook_receipt=self.receipt.name)))
        self.read = self.enterContext(patch.object(frappe.db, "get_value", side_effect=lambda *a, **k: copy.deepcopy(self.receipt)))
        self.ready = self.enterContext(patch.object(activity, "_ready", return_value=True))
        self.core = self.enterContext(patch("crm.api.conversation_activity.internal_apply_customer_activity", return_value={"state": "Processed", "reason_code": "customer_reply_held_bot"}))

    def make_receipt(self, *, event_type="message"):
        payload = canonical({"business_id": "910002", "change": self.change})
        self.receipt = frappe._dict(provider="WhatsApp", account_id=self.account, app_id="910003", event_type=event_type,
            event_id=self.message["id"], payload=payload, payload_hash=hashlib.sha256(payload.encode()).hexdigest(), state="Processing",
            attempts=1, lease_until=now_datetime() + timedelta(minutes=5))
        self.receipt.name = self.receipt.event_key = digest([self.receipt[key] for key in ("provider", "app_id", "account_id", "event_type", "event_id")])
        self.scoped = ScopedChange("910002", "910003", ("exact-account",), copy.deepcopy(self.change))
        if getattr(self, "read", None):
            frappe.flags.meta_webhook_receipt = self.receipt.name

    def consume(self):
        return activity.consume_customer_activity(self.receipt, self.scoped)

    def test_exact_provider_timestamp_and_receipt_forwarded_without_content(self):
        result = self.consume()
        self.assertEqual(result["reason_code"], "customer_reply_held_bot")
        self.core.assert_called_once_with("WhatsApp", self.account, self.peer, receipt_name=self.receipt.name, provider_timestamp=1788980400)
        self.assertIs(self.read.call_args.kwargs["for_update"], True)
        self.assertNotIn("raw receipt only", repr(self.core.call_args))

    def test_http_or_forged_worker_context_denied_before_storage_or_core(self):
        with patch.object(frappe, "request", object()), self.assertRaisesRegex(ReceiptError, "customer_activity_worker_required"):
            self.consume()
        frappe.flags.meta_webhook_receipt = "wrong"
        with self.assertRaisesRegex(ReceiptError, "customer_activity_worker_required"):
            self.consume()
        self.read.assert_not_called()
        self.core.assert_not_called()

    def test_caller_changed_receipt_cannot_replace_durable_atom(self):
        actual = copy.deepcopy(self.receipt)
        self.read.side_effect = None
        self.read.return_value = actual
        self.receipt.payload = self.receipt.payload.replace("raw receipt only", "replacement")
        with self.assertRaises(ReceiptError):
            self.consume()
        self.core.assert_not_called()

    def test_scope_app_business_change_or_multiple_accounts_is_rejected(self):
        scopes = [ScopedChange("other", "910003", ("exact-account",), self.change),
                  ScopedChange("910002", "other", ("exact-account",), self.change),
                  ScopedChange("910002", "910003", ("a", "b"), self.change),
                  ScopedChange("910002", "910003", ("exact-account",), {"field": "history", "value": {}})]
        for scoped in scopes:
            self.scoped = scoped
            with self.assertRaises(ReceiptError):
                self.consume()
        self.core.assert_not_called()

    def test_later_invalid_sibling_and_mixed_atom_cannot_reach_control(self):
        self.change["value"]["messages"].append(copy.deepcopy(self.message))
        self.make_receipt()
        with self.assertRaises(ReceiptError):
            self.consume()
        self.change["value"]["messages"].pop()
        for key in ("statuses", "message_echoes", "history", "state_sync"):
            self.change["value"][key] = []
            self.make_receipt()
            with self.assertRaises(ReceiptError):
                self.consume()
            del self.change["value"][key]
        self.core.assert_not_called()

    def test_missing_millisecond_bool_and_noncanonical_timestamp_rejected(self):
        for timestamp in (None, True, 1788980400000, " 1788980400", "1e9", "-1", 0):
            self.message["timestamp"] = timestamp
            self.make_receipt()
            with self.assertRaises(ReceiptError):
                self.consume()
        self.core.assert_not_called()

    def test_integer_provider_seconds_are_supported_without_receipt_time_substitution(self):
        self.message["timestamp"] = 1788980400
        self.make_receipt()
        self.receipt.received_at = "2099-01-01 00:00:00"
        self.consume()
        self.assertEqual(self.core.call_args.kwargs["provider_timestamp"], 1788980400)

    def test_non_numeric_peer_and_account_are_rejected_without_normalization(self):
        for peer in ("+5215550100999", " 5215550100999", "staff@example.test", 5215550100999):
            self.message["from"] = peer
            self.make_receipt()
            with self.assertRaises(ReceiptError):
                self.consume()
        self.core.assert_not_called()

    def test_history_echo_and_nonprocessing_receipt_are_rejected(self):
        for event_type in ("history", "smb_message_echoes", "status"):
            self.make_receipt(event_type=event_type)
            with self.assertRaises(ReceiptError):
                self.consume()
        self.make_receipt()
        self.receipt.state = "Processed"
        with self.assertRaises(ReceiptError):
            self.consume()
        self.core.assert_not_called()

    def test_missing_core_schema_preserves_raw_intake_without_claiming_hold(self):
        self.ready.return_value = False
        self.assertEqual(self.consume(), {"state": "Ignored", "reason_code": "customer_activity_control_unavailable"})
        self.core.assert_not_called()

    def test_processing_without_actual_attempt_or_live_lease_is_denied(self):
        for values in ({"attempts": 0}, {"attempts": True}, {"lease_until": None}, {"lease_until": "invalid"},
                       {"lease_until": now_datetime() - timedelta(seconds=1)}):
            self.make_receipt()
            self.receipt.update(values)
            with self.assertRaisesRegex(ReceiptError, "customer_activity_claim_required"):
                self.consume()
        self.core.assert_not_called()

    def test_core_failure_propagates_to_outer_receipt_without_rollback(self):
        self.core.side_effect = RuntimeError("fictional core failure")
        with patch.object(frappe.db, "rollback") as rollback, patch.object(frappe.db, "commit") as commit:
            with self.assertRaises(RuntimeError):
                self.consume()
            rollback.assert_not_called()
            commit.assert_not_called()

    def test_generic_replay_flag_does_not_suppress_trusted_customer_reply(self):
        frappe.flags.meta_webhook_replay = True
        self.consume()
        self.core.assert_called_once()




def sign(raw, secret=SECRET):
    return "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()




class TestFlowEndpointOnSite(IntegrationTestCase__flow_endpoint):
    """Through frappe.handler.execute_cmd as a Guest, like Meta's request; a custom WhatsApp Flow
    Data DocType stands in for the store a site may add."""

    STORE = "WhatsApp Flow Data"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.made_store = not frappe.db.exists("DocType", cls.STORE)
        if cls.made_store:
            frappe.get_doc({
                "doctype": "DocType", "name": cls.STORE, "module": "Frappe Whatsapp", "custom": 1,
                "autoname": "hash",
                "fields": [
                    {"fieldname": "flow_token", "fieldtype": "Data", "label": "Flow Token"},
                    {"fieldname": "last_screen", "fieldtype": "Data", "label": "Last Screen"},
                    {"fieldname": "data", "fieldtype": "Long Text", "label": "Data"},
                ],
                "permissions": [{"role": "System Manager", "read": 1, "write": 1, "create": 1}],
            }).insert(ignore_permissions=True)
            frappe.db.commit()

    @classmethod
    def tearDownClass(cls):
        frappe.set_user("Administrator")
        if cls.made_store:
            frappe.delete_doc("DocType", cls.STORE, force=True, ignore_permissions=True)
            frappe.db.commit()
        super().tearDownClass()

    def setUp(self):
        suffix = frappe.generate_hash(length=8)
        self.secret = frappe.generate_hash(length=32)
        self.account = frappe.get_doc({
            "doctype": "WhatsApp Account", "account_name": f"Flows {suffix}", "status": "Active", "mode": "Live",
            "app_id": f"app-{suffix}", "app_secret": self.secret, "business_id": f"waba-{suffix}",
            "phone_id": f"phone-{suffix}",
        }).insert(ignore_permissions=True)
        self.token = f"flow-{suffix}"
        message = frappe.new_doc("WhatsApp Message")
        message.update({"type": "Outgoing", "to": "5215550001111", "whatsapp_account": self.account.name,
                        "message_type": "Manual", "content_type": "flow", "flow_token": self.token,
                        "status": "Success"})
        message.name = f"WA-FLOW-{suffix}"
        message.db_insert()
        self.record = frappe.get_doc({"doctype": self.STORE, "flow_token": self.token,
                                      "data": json.dumps({"nombre": "Ana"})}).insert(ignore_permissions=True)
        self.logs = frappe.db.count("Error Log", {"method": flow_endpoint.LOG_TITLE})

    def tearDown(self):
        frappe.set_user("Administrator")
        frappe.db.rollback()

    def call(self, body, *, secret=None, signed=True, method="POST"):
        from frappe.handler import execute_cmd
        from frappe.utils import set_request

        raw = json.dumps(body).encode()
        headers = {"X-Hub-Signature-256": sign(raw, secret or self.secret)} if signed else {}
        set_request(method=method, path="/api/method/" + METHOD, data=raw, headers=headers,
                    content_type="application/json")
        frappe.local.form_dict = frappe._dict()
        frappe.local.response = frappe._dict()
        frappe.set_user("Guest")
        try:
            message = execute_cmd(METHOD)
        finally:
            frappe.set_user("Administrator")
        return frappe.local.response.get("http_status_code", 200), message

    def exchange(self, token=None):
        return {"version": "3.0", "action": "data_exchange", "screen": "DATOS", "flow_token": token or self.token,
                "data": {"telefono": "5550001111"}}

    def assert_unchanged(self):
        self.record.reload()
        self.assertEqual(json.loads(self.record.data), {"nombre": "Ana"})
        self.assertFalse(self.record.last_screen)
        self.assertEqual(frappe.db.count("Error Log", {"method": flow_endpoint.LOG_TITLE}), self.logs)

    def test_post_only(self):
        self.assertEqual(frappe.allowed_http_methods_for_whitelisted_func[flow_endpoint.handle_flow_request],
                         ["POST"])
        with self.assertRaises(frappe.PermissionError):
            self.call(self.exchange(), method="GET")
        self.assert_unchanged()

    def test_unsigned_and_wrongly_signed_posts_change_nothing(self):
        self.assertEqual(self.call(self.exchange(), signed=False)[0], flow_endpoint.BAD_SIGNATURE)
        self.assert_unchanged()
        self.assertEqual(self.call(self.exchange(), secret="attacker")[0], flow_endpoint.BAD_SIGNATURE)
        self.assert_unchanged()

    def test_signed_post_saves(self):
        self.assertEqual(self.call(self.exchange()), (200, {"data": {}}))
        self.record.reload()
        self.assertEqual(json.loads(self.record.data), {"nombre": "Ana", "telefono": "5550001111"})
        self.assertEqual(self.record.last_screen, "DATOS")
        self.assertEqual(self.call({"version": "3.0", "action": "ping"}), (200, {"data": {"status": "active"}}))

    def test_token_the_site_never_sent_changes_nothing(self):
        self.assertEqual(self.call(self.exchange("flow-never-sent"))[0], flow_endpoint.TOKEN_NOT_VALID)
        self.assert_unchanged()

    def test_encrypted_payload_is_not_read(self):
        body = {"encrypted_flow_data": "c2VjcmV0", "encrypted_aes_key": "a2V5", "initial_vector": "aXY="}
        self.assertEqual(self.call(body)[0], flow_endpoint.CANNOT_DECRYPT)
        (log,) = frappe.get_all("Error Log", filters={"method": flow_endpoint.LOG_TITLE}, fields=["error"],
                                order_by="creation desc", limit=1)
        self.assertNotIn("c2VjcmV0", log.error)




class TestWhatsAppFlow(FrappeTestCase):
    """Test cases for WhatsApp Flow feature."""

    def setUp(self):
        """Set up test data."""
        # Create a test WhatsApp Account if it doesn't exist
        if not frappe.db.exists("WhatsApp Account", "Test Account"):
            frappe.get_doc({
                "doctype": "WhatsApp Account",
                "token": "test-token",
                "account_name": "Test Account",
                "url": "https://graph.facebook.com",
                "version": "v18.0",
                "phone_id": "123456789",
                "business_id": "987654321",
                "token": "test_token"
            }).insert(ignore_permissions=True)

    def tearDown(self):
        """Clean up test data."""
        # Delete test flows
        for flow in frappe.get_all("WhatsApp Flow", filters={"flow_name": ["like", "Test%"]}):
            frappe.delete_doc("WhatsApp Flow", flow.name, force=True)

    def create_test_flow(self, flow_name, screens_data, fields_data):
        """Helper to create a test flow."""
        flow = frappe.get_doc({
            "doctype": "WhatsApp Flow",
            "flow_name": flow_name,
            "whatsapp_account": "Test Account",
            "category": "OTHER",
            "data_api_version": "7.3",
            "screens": screens_data,
            "fields": fields_data
        })
        flow.insert(ignore_permissions=True)
        return flow

    def test_single_screen_flow_json_generation(self):
        """Test flow JSON generation for a single screen flow."""
        screens = [{
            "screen_id": "WELCOME",
            "screen_title": "Welcome",
            "terminal": 1
        }]
        fields = [{
            "screen": "WELCOME",
            "field_name": "user_name",
            "field_type": "TextInput",
            "label": "Your Name",
            "required": 1,
            "enabled": 1
        }]

        flow = self.create_test_flow("Test Single Screen", screens, fields)
        flow_json = json.loads(flow.flow_json)

        # Verify structure
        self.assertEqual(flow_json["version"], "7.3")
        self.assertEqual(len(flow_json["screens"]), 1)

        # Verify screen
        screen = flow_json["screens"][0]
        self.assertEqual(screen["id"], "WELCOME")
        self.assertEqual(screen["title"], "Welcome")
        self.assertTrue(screen.get("terminal"))
        self.assertTrue(screen.get("success"))

        # Verify no routing_model or data_api_version (client-only flow)
        self.assertNotIn("routing_model", flow_json)
        self.assertNotIn("data_api_version", flow_json)

    def test_multi_screen_flow_json_generation(self):
        """Test flow JSON generation for multi-screen flow."""
        screens = [
            {"screen_id": "contact", "screen_title": "Contact Details", "terminal": 0},
            {"screen_id": "booking", "screen_title": "Booking Details", "terminal": 1}
        ]
        fields = [
            {"screen": "contact", "field_name": "name", "field_type": "TextInput", "label": "Name", "required": 1, "enabled": 1},
            {"screen": "contact", "field_name": "mobile", "field_type": "TextInput", "label": "Mobile", "required": 1, "enabled": 1},
            {"screen": "booking", "field_name": "date", "field_type": "TextInput", "label": "Date", "required": 1, "enabled": 1}
        ]

        flow = self.create_test_flow("Test Multi Screen", screens, fields)
        flow_json = json.loads(flow.flow_json)

        # Verify two screens
        self.assertEqual(len(flow_json["screens"]), 2)

        # First screen should have empty data (no incoming data)
        self.assertEqual(flow_json["screens"][0]["data"], {})

        # Second screen should have data declarations for fields from first screen
        second_screen_data = flow_json["screens"][1]["data"]
        self.assertIn("name", second_screen_data)
        self.assertIn("mobile", second_screen_data)
        self.assertEqual(second_screen_data["name"]["type"], "string")

    def test_navigate_action_payload(self):
        """Test that navigate action includes correct payload."""
        screens = [
            {"screen_id": "screen1", "screen_title": "Screen 1", "terminal": 0},
            {"screen_id": "screen2", "screen_title": "Screen 2", "terminal": 1}
        ]
        fields = [
            {"screen": "screen1", "field_name": "field1", "field_type": "TextInput", "label": "Field 1", "required": 1, "enabled": 1}
        ]

        flow = self.create_test_flow("Test Navigate", screens, fields)
        flow_json = json.loads(flow.flow_json)

        # Find the footer in first screen
        first_screen = flow_json["screens"][0]
        footer = None
        for child in first_screen["layout"]["children"]:
            if child.get("type") == "Footer":
                footer = child
                break

        self.assertIsNotNone(footer)
        action = footer["on-click-action"]
        self.assertEqual(action["name"], "navigate")
        self.assertEqual(action["next"]["name"], "screen2")

        # Payload should reference form fields
        self.assertEqual(action["payload"]["field1"], "${form.field1}")

    def test_complete_action_payload(self):
        """Test that complete action includes all accumulated data."""
        screens = [
            {"screen_id": "screen1", "screen_title": "Screen 1", "terminal": 0},
            {"screen_id": "screen2", "screen_title": "Screen 2", "terminal": 1}
        ]
        fields = [
            {"screen": "screen1", "field_name": "name", "field_type": "TextInput", "label": "Name", "enabled": 1},
            {"screen": "screen2", "field_name": "email", "field_type": "TextInput", "label": "Email", "enabled": 1}
        ]

        flow = self.create_test_flow("Test Complete", screens, fields)
        flow_json = json.loads(flow.flow_json)

        # Find footer in terminal screen
        terminal_screen = flow_json["screens"][1]
        footer = None
        for child in terminal_screen["layout"]["children"]:
            if child.get("type") == "Footer":
                footer = child
                break

        self.assertIsNotNone(footer)
        action = footer["on-click-action"]
        self.assertEqual(action["name"], "complete")

        # Payload should include data from previous screen and form from current
        payload = action["payload"]
        self.assertEqual(payload["name"], "${data.name}")  # From previous screen
        self.assertEqual(payload["email"], "${form.email}")  # From current screen

    def test_text_display_components(self):
        """Test text display components (TextHeading, TextBody, etc.)."""
        screens = [{"screen_id": "info", "screen_title": "Info", "terminal": 1}]
        fields = [
            {"screen": "info", "field_name": "heading", "field_type": "TextHeading", "label": "Welcome!", "enabled": 1},
            {"screen": "info", "field_name": "body", "field_type": "TextBody", "label": "Please fill the form", "enabled": 1}
        ]

        flow = self.create_test_flow("Test Text Components", screens, fields)
        flow_json = json.loads(flow.flow_json)

        children = flow_json["screens"][0]["layout"]["children"]

        # Text components should have type and text properties
        heading = children[0]
        self.assertEqual(heading["type"], "TextHeading")
        self.assertEqual(heading["text"], "Welcome!")

        body = children[1]
        self.assertEqual(body["type"], "TextBody")
        self.assertEqual(body["text"], "Please fill the form")

    def test_dropdown_with_options(self):
        """Test dropdown field with options."""
        screens = [{"screen_id": "select", "screen_title": "Select", "terminal": 1}]
        fields = [{
            "screen": "select",
            "field_name": "country",
            "field_type": "Dropdown",
            "label": "Country",
            "enabled": 1,
            "options": json.dumps([
                {"id": "us", "title": "United States"},
                {"id": "uk", "title": "United Kingdom"},
                {"id": "in", "title": "India"}
            ])
        }]

        flow = self.create_test_flow("Test Dropdown", screens, fields)
        flow_json = json.loads(flow.flow_json)

        children = flow_json["screens"][0]["layout"]["children"]
        dropdown = children[0]

        self.assertEqual(dropdown["type"], "Dropdown")
        self.assertEqual(dropdown["name"], "country")
        self.assertEqual(len(dropdown["data-source"]), 3)
        self.assertEqual(dropdown["data-source"][0]["id"], "us")

    def test_dropdown_bound_to_send_data(self):
        """Options written as ${data.key} come from the send's payload, declared on the screen."""
        screens = [{"screen_id": "pick", "screen_title": "Pick", "terminal": 1}]
        fields = [{
            "screen": "pick",
            "field_name": "slot",
            "field_type": "Dropdown",
            "label": "Time",
            "enabled": 1,
            "options": "${data.slots}",
        }]

        flow = self.create_test_flow("Test Bound Dropdown", screens, fields)
        flow_json = json.loads(flow.flow_json)
        screen = flow_json["screens"][0]

        self.assertEqual(screen["layout"]["children"][0]["data-source"], "${data.slots}")
        self.assertEqual(screen["data"]["slots"]["type"], "array")
        self.assertIn("__example__", screen["data"]["slots"])

    def test_text_input_validation(self):
        """Test text input with min/max chars."""
        screens = [{"screen_id": "form", "screen_title": "Form", "terminal": 1}]
        fields = [{
            "screen": "form",
            "field_name": "phone",
            "field_type": "TextInput",
            "label": "Phone",
            "enabled": 1,
            "min_chars": 10,
            "max_chars": 15,
            "error_message": "Phone must be 10-15 digits"
        }]

        flow = self.create_test_flow("Test Validation", screens, fields)
        flow_json = json.loads(flow.flow_json)

        children = flow_json["screens"][0]["layout"]["children"]
        phone_field = children[0]

        self.assertEqual(phone_field["min-chars"], 10)
        self.assertEqual(phone_field["max-chars"], 15)
        self.assertEqual(phone_field["error-message"], "Phone must be 10-15 digits")

    def test_disabled_fields_excluded(self):
        """Test that disabled fields are not included in flow JSON."""
        screens = [{"screen_id": "form", "screen_title": "Form", "terminal": 1}]
        fields = [
            {"screen": "form", "field_name": "active", "field_type": "TextInput", "label": "Active", "enabled": 1},
            {"screen": "form", "field_name": "disabled", "field_type": "TextInput", "label": "Disabled", "enabled": 0}
        ]

        flow = self.create_test_flow("Test Disabled", screens, fields)
        flow_json = json.loads(flow.flow_json)

        children = flow_json["screens"][0]["layout"]["children"]
        field_names = [c.get("name") for c in children if c.get("name")]

        self.assertIn("active", field_names)
        self.assertNotIn("disabled", field_names)

    def test_validation_requires_screen(self):
        """Test that flow validation requires at least one screen."""
        with self.assertRaises(frappe.ValidationError):
            flow = frappe.get_doc({
                "doctype": "WhatsApp Flow",
                "flow_name": "Test No Screens",
                "whatsapp_account": "Test Account",
                "category": "OTHER",
                "screens": [],
                "fields": []
            })
            flow.insert(ignore_permissions=True)

    def test_validation_requires_terminal_screen(self):
        """Test that flow validation requires at least one terminal screen."""
        with self.assertRaises(frappe.ValidationError):
            flow = frappe.get_doc({
                "doctype": "WhatsApp Flow",
                "flow_name": "Test No Terminal",
                "whatsapp_account": "Test Account",
                "category": "OTHER",
                "screens": [{"screen_id": "s1", "screen_title": "Screen 1", "terminal": 0}],
                "fields": []
            })
            flow.insert(ignore_permissions=True)

    def test_validation_duplicate_screen_ids(self):
        """Test that flow validation catches duplicate screen IDs."""
        with self.assertRaises(frappe.ValidationError):
            flow = frappe.get_doc({
                "doctype": "WhatsApp Flow",
                "flow_name": "Test Duplicate",
                "whatsapp_account": "Test Account",
                "category": "OTHER",
                "screens": [
                    {"screen_id": "same", "screen_title": "Screen 1", "terminal": 0},
                    {"screen_id": "same", "screen_title": "Screen 2", "terminal": 1}
                ],
                "fields": []
            })
            flow.insert(ignore_permissions=True)

    def test_client_only_flow_no_endpoint_fields(self):
        """Test that generated JSON is client-only (no endpoint required)."""
        screens = [{"screen_id": "test", "screen_title": "Test", "terminal": 1}]
        fields = [{"screen": "test", "field_name": "f1", "field_type": "TextInput", "label": "F1", "enabled": 1}]

        flow = self.create_test_flow("Test Client Only", screens, fields)
        flow_json = json.loads(flow.flow_json)

        # Client-only flows should NOT have these fields
        self.assertNotIn("routing_model", flow_json)
        self.assertNotIn("data_api_version", flow_json)
        self.assertNotIn("data_channel_uri", flow_json)

        # Should have version and screens
        self.assertIn("version", flow_json)
        self.assertIn("screens", flow_json)




class TestWhatsAppFlowMessage(FrappeTestCase):
    """Test cases for sending WhatsApp Flow messages."""

    def test_flow_message_structure(self):
        """Test the structure of flow message data."""
        # This tests the message building logic without actually sending

        # Mock flow doc
        class MockFlow:
            flow_id = "123456789"
            flow_cta = "Open Form"
            status = "Draft"
            screens = [type('Screen', (), {'screen_id': 'test'})()]

        class MockMessage(WhatsAppMessage):
            def __init__(self):
                self.content_type = "flow"
                self.flow = "Test Flow"
                self.flow_cta = "Fill Form"
                self.flow_screen = "contact"
                self.flow_token = "test_token_123"
                self.message = "Please complete the form"
                self.to = "919876543210"

        # Verify the expected message structure
        expected_keys = ["flow_message_version", "flow_id", "flow_cta", "flow_action", "flow_action_payload", "flow_token"]



        # The actual structure would be built in before_insert
        # Here we just verify the expected fields exist in our implementation


class TestFlowEndpoint(FrappeTestCase):
    """Test cases for flow endpoint handler."""

    def test_health_check(self):
        """Test endpoint health check response."""
        from frappe_whatsapp.frappe_whatsapp.api.flow_endpoint import handle_init

        response = handle_init(None, "INIT", {})
        self.assertIn("screen", response)
        self.assertIn("data", response)

    def test_ping_action(self):
        """Test ping action response."""
        # The endpoint should respond to ping with status: active
        expected_response = {"data": {"status": "active"}}


if __name__ == "__main__":
    unittest.main()
