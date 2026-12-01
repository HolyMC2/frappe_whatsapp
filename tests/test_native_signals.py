"""Read and «escribiendo…» on one exact customer message (native_signals + the guard).

The transport guard holds every `status`/`typing_indicator` body unless CRM lends
its exact grant for this account, kind and message; native_signals posts only for
the customer's own incoming row. Provider doubles only: no Meta request leaves
the process.
"""

import json
import sys
import types
import unittest
from unittest.mock import Mock, patch

import frappe

from frappe_whatsapp import legacy_outbox, native_signals, transport
from frappe_whatsapp.frappe_whatsapp.tests.test_native_outbox import Response

ACCOUNT_ID = "9941001"
PEER = "5216691234567"
WAMID = "wamid.customer-fixture"
URL = f"https://graph.facebook.com/v23.0/{ACCOUNT_ID}/messages"


def grant(kind="read", message_id=WAMID, account_id=ACCOUNT_ID, provider="WhatsApp"):
    return ("conv-name", provider, account_id, PEER, kind, message_id, "nonce")


class GrantMixin:
    """Stands in for crm.api.conversation_signals: what `deliver` lends right now."""

    def lend(self, value):
        module = types.ModuleType("crm.api.conversation_signals")
        module.granted_signal = lambda: value
        module.require_signal = Mock(
            side_effect=lambda *args: None
            if value and tuple(args) == value[1:6]
            else (_ for _ in ()).throw(frappe.PermissionError("no grant"))
        )
        self.enterContext(patch.dict(sys.modules, {"crm.api.conversation_signals": module}))
        return module


class TestBody(unittest.TestCase):
    def test_read_and_typing_bodies_are_fixed(self):
        self.assertEqual(
            json.loads(native_signals.body("read", WAMID)),
            {"messaging_product": "whatsapp", "status": "read", "message_id": WAMID},
        )
        self.assertEqual(
            json.loads(native_signals.body("typing", WAMID))["typing_indicator"], {"type": "text"}
        )

    def test_anything_else_is_refused(self):
        for kind, message_id in (("seen", WAMID), ("read", "not-a-wamid"), ("read", None), ("typing", "wamid.a b")):
            with self.subTest(kind=kind, message_id=message_id), self.assertRaises(ValueError):
                native_signals.body(kind, message_id)


class TestGuard(GrantMixin, unittest.TestCase):
    def setUp(self):
        self.account = frappe._dict(name="fictional-account", phone_id=ACCOUNT_ID, version="v23.0", mode="Live", status="Active")
        self.account.get_password = Mock(return_value="fictional-token")
        self.enterContext(patch.object(frappe, "flags", frappe._dict()))
        self.enterContext(patch.object(frappe, "get_installed_apps", return_value=[]))
        self.enterContext(patch.object(transport, "resolve_account", return_value=self.account))
        self.enterContext(patch.object(frappe.db, "get_values", return_value=[self.account]))
        self.http = self.enterContext(
            patch.object(transport.requests, "request", side_effect=lambda *a, **k: Response(payload={"success": True}))
        )

    def post(self, body):
        return transport.raw(self.account, "POST", URL, data=json.dumps(body))

    def test_the_granted_read_and_typing_bodies_pass_as_sent(self):
        for kind in ("read", "typing"):
            with self.subTest(kind=kind):
                self.lend(grant(kind))
                self.post(json.loads(native_signals.body(kind, WAMID)))
                self.assertEqual(json.loads(self.http.call_args.kwargs["data"]), json.loads(native_signals.body(kind, WAMID)))
        self.assertEqual(self.http.call_count, 2)

    def test_without_the_exact_grant_they_stay_held(self):
        read = json.loads(native_signals.body("read", WAMID))
        typing = json.loads(native_signals.body("typing", WAMID))
        for lent, body in (
            (None, read),
            (grant("read", "wamid.another-message"), read),
            (grant("read"), typing),  # a read grant never shows «escribiendo…»
            (grant("read", account_id="9941999"), read),
            (grant("read", provider="Messenger"), read),
            (grant("read"), {**read, "to": PEER}),
            (grant("read"), {**read, "status": "delivered"}),
            (grant("typing"), {**typing, "typing_indicator": {"type": "audio"}}),
            (grant("read"), {"recipient": {"id": PEER}, "sender_action": "mark_seen"}),
        ):
            with self.subTest(lent=lent, body=body):
                self.lend(lent)
                with self.assertRaisesRegex(legacy_outbox.LegacySendBlocked, "legacy_action_recipient_unverified"):
                    self.post(body)
        self.http.assert_not_called()


class TestSendSignal(GrantMixin, unittest.TestCase):
    def setUp(self):
        self.conversation = frappe._dict(
            name="conv-name", provider="WhatsApp", account_id=ACCOUNT_ID, peer_id=PEER, account_record="fictional-account"
        )
        self.account = frappe._dict(name="fictional-account", phone_id=ACCOUNT_ID, version="v23.0", mode="Live", status="Active")
        self.enterContext(patch.object(native_signals, "_account", return_value=(self.account, "fictional-token")))
        self.rows = self.enterContext(
            patch.object(frappe.db, "get_values", return_value=[frappe._dict({"from": PEER, "whatsapp_account": "fictional-account"})])
        )
        self.raw = self.enterContext(patch.object(transport, "raw", return_value=Response(payload={"success": True})))

    def test_posts_once_for_the_customer_s_own_message(self):
        self.lend(grant("typing"))
        self.assertEqual(native_signals.send_signal(self.conversation, "typing", WAMID), "accepted")
        args, kwargs = self.raw.call_args
        self.assertEqual(args[1:], ("POST", URL))
        self.assertEqual(json.loads(kwargs["data"])["typing_indicator"], {"type": "text"})
        self.assertFalse(kwargs["allow_redirects"])

    def test_without_crm_s_grant_nothing_is_posted(self):
        self.lend(None)
        self.assertEqual(native_signals.send_signal(self.conversation, "read", WAMID), "signal_authority_required")
        self.raw.assert_not_called()

    def test_another_customer_s_message_is_never_marked(self):
        self.lend(grant("read"))
        for row in ({"from": "5216690000000", "whatsapp_account": "fictional-account"},
                    {"from": PEER, "whatsapp_account": "another-account"}):
            with self.subTest(row=row):
                self.rows.return_value = [frappe._dict(row)]
                self.assertEqual(native_signals.send_signal(self.conversation, "read", WAMID), "message_not_this_customer")
        self.rows.return_value = []
        self.assertEqual(native_signals.send_signal(self.conversation, "read", WAMID), "message_not_this_customer")
        self.raw.assert_not_called()

    def test_a_refusal_or_an_unclear_answer_is_a_reason_not_an_exception(self):
        self.lend(grant("read"))
        for response, reason in (
            (Response(status=400, payload={"error": {"code": 100}}), "provider_rejected"),
            (Response(status=500, payload={}), "provider_response_uncertain"),
            (Response(payload={"success": False}), "provider_response_uncertain"),
        ):
            with self.subTest(reason=reason):
                self.raw.return_value = response
                self.assertEqual(native_signals.send_signal(self.conversation, "read", WAMID), reason)
        self.raw.side_effect = TimeoutError("fictional")
        self.assertEqual(native_signals.send_signal(self.conversation, "read", WAMID), "provider_response_uncertain")


if __name__ == "__main__":
    unittest.main()
