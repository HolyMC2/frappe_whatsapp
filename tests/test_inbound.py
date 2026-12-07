"""HTTP boundary proofs; synthetic credentials, no transport or ingestion writes.

Merged here: test_flow_endpoint.py, test_coexistence.py, test_button_payloads.py, test_template_transport.py, test_receipt_recipient_spelling.py, test_wa_id_echo.py.
- test_flow_endpoint: The WhatsApp Flows endpoint answers only POSTs Meta signed, and writes only for a token this site sent.
- test_coexistence: Raw signed coexistence envelopes and actual projections; provider sends forbidden.
- test_button_payloads: Button transport contract: fictional provider fixtures, no site or HTTP writes.
- test_template_transport: Document/template composition with mocked Meta and no database or real sends.
- test_receipt_recipient_spelling: A delivery receipt reaches the outgoing row that stored the number we dialled.
- test_wa_id_echo: 1f3707c: a send Meta accepted is not failed because Meta answers with its canonical wa_id.
"""

import copy
import hashlib
import hmac
import json
import unittest
from unittest.mock import patch

import frappe
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request
from frappe_whatsapp.utils import signature, webhook
from frappe_whatsapp.frappe_whatsapp.tests.fakes import Account, account, payload

import ast
import inspect
from unittest.mock import Mock
from frappe.tests import IntegrationTestCase

from frappe_whatsapp import coexistence, native_outbox
from frappe_whatsapp.frappe_whatsapp.api import flow_endpoint
from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_message.whatsapp_message import WhatsAppMessage

SECRET = "fictional-app-secret-a"
TOKEN = "flow-token-sent-0001"

from frappe_whatsapp import webhook_receipts as receipts
from contextlib import ExitStack
from pathlib import Path

from frappe_whatsapp import transport, webhook_receipts


FIXTURES = Path(__file__).parent / "fixtures" / "button_replies.json"
import sys
import types
from types import SimpleNamespace
from unittest.mock import mock_open

from frappe_whatsapp import template_vars
from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_message.whatsapp_message import send_template
from frappe_whatsapp.webhook_receipts import ReceiptError

DIALLED = "525550001111"  # what a legacy producer sends and stores
REPORTED = "5215550001111"  # what Meta reports for that same mobile
OTHER = "5215550009999"
import time

from frappe_whatsapp import legacy_outbox
from frappe_whatsapp.frappe_whatsapp.tests.fakes import Response

SENT = "525550001111"  # the short spelling a producer sends
CANONICAL = "5215550001111"  # the id Meta answers for the same mobile
OTHER__wa_id_echo = "525550009999"




class TestSignature(unittest.TestCase):
    def setUp(self):
        self.accounts = [account(), account("b", "app-b", "secret-b", "waba-b", "phone-b")]

    def verify(self, data=None, raw=None, secret="secret-a", header="auto", consume=False):
        raw = raw if raw is not None else json.dumps(data if data is not None else payload()).encode()
        if header == "auto":
            header = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        req = Request(EnvironBuilder(method="POST", data=raw, content_type="application/json",
                      headers={"X-Hub-Signature-256": header} if header is not None else {}).get_environ())
        with patch.object(frappe, "request", req), patch.object(signature, "_accounts", return_value=self.accounts):
            return webhook.post() if consume else signature.verify_request()

    def rejected(self, **kwargs):
        # process_change is the first possible domain/log write. Authentication
        # must finish across the WHOLE batch before it can be invoked once.
        with patch("frappe_whatsapp.webhook_receipts.record_events") as process:
            with self.assertRaises(frappe.PermissionError):
                self.verify(consume=True, **kwargs)
            process.assert_not_called()

    def test_valid_raw_signature_routes_exact_account(self):
        result = self.verify()
        self.assertEqual(result[0].accounts, ("a",))
        self.assertEqual(result[0].app_id, "app-a")

    def test_missing_secret_fails_closed(self):
        self.accounts[0].secret = ""
        self.rejected()

    def test_no_accounts_fails_closed(self):
        self.accounts = []
        self.rejected()

    def test_missing_signature_rejected(self):
        self.rejected(header=None)

    def test_malformed_signatures_rejected(self):
        for header in ("", "sha1=" + "a" * 40, "sha256=no", "sha256=" + "a" * 65, "sha256=ñ"):
            with self.subTest(header=header):
                self.rejected(header=header)

    def test_wrong_secret_rejected(self):
        self.rejected(secret="attacker")

    def test_tampered_raw_body_rejected(self):
        raw = json.dumps(payload()).encode()
        self.rejected(raw=raw + b" ", header=signature.expected_signature("secret-a", raw))

    def test_raw_body_is_only_payload_consumed(self):
        data = payload()
        raw = json.dumps(data, indent=3).encode()
        with patch.object(frappe.local, "form_dict", payload("phone-b", "waba-b")), \
                patch("frappe_whatsapp.webhook_receipts.record_events") as process:
            self.verify(raw=raw, consume=True)
            self.assertEqual(process.call_args.args[0][0]["account_id"], "phone-a")
            self.assertEqual(process.call_args.args[0][0]["payload"]["change"]["value"]["messages"],
                             data["entry"][0]["changes"][0]["value"]["messages"])

    def test_foreign_phone_denied(self):
        self.rejected(data=payload("foreign"))

    def test_unconfigured_waba_denied_even_if_payload_says_none(self):
        self.accounts[0].business_id = None
        self.rejected(data=payload(business="None"))

    def test_foreign_waba_denied(self):
        self.rejected(data=payload(business="foreign"))

    def test_known_different_app_denied(self):
        self.rejected(data=payload("phone-b", "waba-b"))

    def test_valid_first_foreign_later_produces_no_writes(self):
        data = payload()
        data["entry"].extend(payload("phone-b", "waba-b")["entry"])
        self.rejected(data=data)

    def test_disabled_and_demo_accounts_denied(self):
        for key, value in (("status", "Inactive"), ("mode", "Demo")):
            with self.subTest(key=key):
                self.accounts[0][key] = value
                self.rejected()
                self.accounts[0][key] = "Active" if key == "status" else "Live"

    def test_missing_app_id_denied(self):
        self.accounts[0].app_id = None
        self.rejected()

    def test_ambiguous_app_secret_denied(self):
        self.accounts[1].secret = "secret-a"
        self.rejected()

    def test_phone_must_be_unique_in_app_waba(self):
        self.accounts.append(account("duplicate"))
        self.rejected()

    def test_multiple_phones_same_app_all_changes_retained(self):
        self.accounts.append(account("c", phone="phone-c"))
        data = payload()
        data["entry"][0]["changes"].extend(payload("phone-c")["entry"][0]["changes"])
        self.assertEqual([r.accounts for r in self.verify(data=data)], [("a",), ("c",)])

    def test_template_scope_is_waba_and_app(self):
        data = payload()
        data["entry"][0]["changes"] = [{"field": "message_template_status_update",
           "value": {"event": "APPROVED", "message_template_id": "template-a"}}]
        self.assertEqual(self.verify(data=data)[0].accounts, ("a",))

    def test_message_status_requires_phone(self):
        data = payload()
        data["entry"][0]["changes"][0]["value"] = {"statuses": [{"id": "wamid.x", "status": "read"}]}
        self.rejected(data=data)

    def test_malformed_envelopes_denied(self):
        for data in ([], {}, {"object": "page", "entry": []},
                     {"object": "whatsapp_business_account", "entry": {}},
                     {"object": "whatsapp_business_account", "entry": [None]}):
            with self.subTest(data=data):
                self.rejected(data=data)

    def test_duplicate_keys_denied(self):
        self.rejected(raw=b'{"object":"page","object":"whatsapp_business_account","entry":[]}')

    def test_invalid_json_denied(self):
        self.rejected(raw=b'{')

    def test_oversized_body_denied(self):
        self.rejected(raw=b' ' * (signature.MAX_BODY_BYTES + 1))

    def test_no_http_request_is_not_authorization(self):
        with patch.object(frappe, "request", None):
            with self.assertRaises(frappe.PermissionError):
                signature.verify_request()

    def test_scoped_status_queries(self):
        with patch.object(frappe.db, "get_value", return_value=None) as lookup:
            webhook.update_message_status({"statuses": [{"id": "one", "status": "read"},
                                                         {"id": "two", "status": "sent"}]}, ("a",))
        self.assertEqual(lookup.call_count, 2)
        for call in lookup.call_args_list:
            self.assertEqual(call.kwargs["filters"]["whatsapp_account"], ["in", ("a",)])

    def test_template_query_is_scoped(self):
        with patch.object(frappe, "get_all", return_value=[]) as lookup:
            webhook.update_template_status({"message_template_id": "x", "event": "APPROVED"}, ("a",))
        self.assertEqual(lookup.call_args.kwargs["filters"]["whatsapp_account"], ["in", ("a",)])




def sign(raw, secret=SECRET):
    return "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()




class Account__flow_endpoint(frappe._dict):
    def get_password(self, field, **kwargs):
        return self.secret




def account__flow_endpoint(name="Cuenta A", app="app-a", secret=SECRET, **values):
    return Account__flow_endpoint(name=name, app_id=app, secret=secret, status="Active", mode="Live", **values)




class FlowData:
    """A WhatsApp Flow Data record: its saves are the endpoint's only write."""

    def __init__(self, flow_token, data):
        self.name, self.flow_token, self.data, self.last_screen = "WFD-0001", flow_token, data, None
        self.saves = []

    def save(self, ignore_permissions=False):
        self.saves.append(ignore_permissions)




class TestFlowEndpointSignature(unittest.TestCase):
    def setUp(self):
        self.accounts = [account__flow_endpoint(), account__flow_endpoint("Cuenta B", "app-b", "fictional-app-secret-b")]
        # (flow_token, account) of every flow message this site sent
        self.sent = [(TOKEN, "Cuenta A"), ("flow-token-of-b", "Cuenta B")]
        self.record = FlowData(TOKEN, json.dumps({"nombre": "Ana"}))
        self.get_all = Mock(side_effect=self._get_all)
        self.exists = Mock(side_effect=self._exists)
        self.get_doc = Mock(side_effect=lambda doctype, name: self.record)
        self.log_error = Mock()
        self.rollback = Mock()
        self.accounts_read = Mock(side_effect=lambda: self.accounts)

    def _get_all(self, doctype, filters=None, **kwargs):
        self.assertEqual(doctype, "WhatsApp Message")
        self.assertEqual(filters["type"], "Outgoing")
        allowed = filters["whatsapp_account"][1]
        return [frappe._dict(name=f"WA-{token}", whatsapp_account=owner, flow=None, flow_token=token)
                for token, owner in self.sent if token == filters["flow_token"] and owner in allowed][:1]

    def _exists(self, doctype, filters=None, *args, **kwargs):
        if doctype == "DocType":
            return filters == "WhatsApp Flow Data"
        self.assertEqual(doctype, "WhatsApp Flow Data")
        return self.record.name if filters == {"flow_token": self.record.flow_token} else None

    def call(self, body, header="auto", secret=SECRET, method="POST"):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        if header == "auto":
            header = sign(raw, secret)
        headers = {} if header is None else {"X-Hub-Signature-256": header}
        request = Request(EnvironBuilder(method=method, data=raw, content_type="application/json",
                                         headers=headers).get_environ())
        self.response = frappe._dict()
        with (
            patch.object(frappe, "request", request),
            patch.object(frappe.local, "response", self.response, create=True),
            patch.object(signature, "_accounts", self.accounts_read),
            patch.object(frappe, "get_all", self.get_all),
            patch.object(frappe.db, "exists", self.exists),
            patch.object(frappe, "get_doc", self.get_doc),
            patch.object(frappe, "log_error", self.log_error),
            patch.object(frappe.db, "rollback", self.rollback),
        ):
            return flow_endpoint.handle_flow_request()

    def status(self):
        return self.response.get("http_status_code", 200)

    def assert_untouched(self, *, accounts_read=True):
        self.assertEqual(self.record.saves, [])
        self.assertEqual(json.loads(self.record.data), {"nombre": "Ana"})
        self.get_doc.assert_not_called()
        self.log_error.assert_not_called()
        if not accounts_read:
            self.accounts_read.assert_not_called()
            self.get_all.assert_not_called()

    def exchange(self, token=TOKEN, **data):
        return {"version": "3.0", "action": "data_exchange", "screen": "DATOS", "flow_token": token,
                "data": data or {"telefono": "5550001111"}}

    def test_only_a_guest_post_is_whitelisted(self):
        tree = ast.parse(inspect.getsource(flow_endpoint))
        function = next(node for node in tree.body
                        if isinstance(node, ast.FunctionDef) and node.name == "handle_flow_request")
        (decorator,) = function.decorator_list
        keywords = {kw.arg: ast.literal_eval(kw.value) for kw in decorator.keywords}
        self.assertEqual(keywords, {"allow_guest": True, "methods": ["POST"]})

    def test_signed_data_exchange_saves_the_answers(self):
        self.assertEqual(self.call(self.exchange()), {"data": {}})
        self.assertEqual(self.status(), 200)
        self.assertEqual(self.record.saves, [True])
        self.assertEqual(json.loads(self.record.data), {"nombre": "Ana", "telefono": "5550001111"})
        self.assertEqual(self.record.last_screen, "DATOS")
        self.log_error.assert_not_called()

    def test_signed_ping_and_init_answer_as_before(self):
        self.assertEqual(self.call({"version": "3.0", "action": "ping"}), {"data": {"status": "active"}})
        self.get_all.assert_not_called()
        init = {"version": "3.0", "action": "INIT", "screen": "BIENVENIDA", "flow_token": TOKEN}
        self.assertEqual(self.call(init), {"screen": "BIENVENIDA", "data": {}})
        self.assertEqual(self.status(), 200)
        self.assertEqual(self.record.saves, [])

    def test_unsigned_post_is_refused_before_anything_is_read(self):
        self.assertIsNone(self.call(self.exchange(), header=None))
        self.assertEqual(self.status(), flow_endpoint.BAD_SIGNATURE)
        self.assert_untouched(accounts_read=False)

    def test_malformed_signatures_are_refused_without_write(self):
        for header in ("", "sha1=" + "a" * 40, "sha256=", "sha256=no", "sha256=" + "a" * 65, "SHA256=" + "a" * 64):
            with self.subTest(header=header):
                self.call(self.exchange(), header=header)
                self.assertEqual(self.status(), flow_endpoint.BAD_SIGNATURE)
                self.assert_untouched(accounts_read=False)

    def test_wrong_secret_is_refused_without_write(self):
        self.call(self.exchange(), secret="attacker")
        self.assertEqual(self.status(), flow_endpoint.BAD_SIGNATURE)
        self.assert_untouched()
        self.get_all.assert_not_called()

    def test_tampered_body_is_refused_without_write(self):
        raw = json.dumps(self.exchange()).encode()
        tampered = json.dumps(self.exchange(telefono="5559999999")).encode()
        self.call(tampered, header=sign(raw))
        self.assertEqual(self.status(), flow_endpoint.BAD_SIGNATURE)
        self.assert_untouched()

    def test_get_is_refused_without_write(self):
        self.call(self.exchange(), method="GET")
        self.assertEqual(self.status(), flow_endpoint.BAD_SIGNATURE)
        self.assert_untouched(accounts_read=False)

    def test_a_secret_of_an_inactive_or_demo_account_signs_nothing(self):
        for values in ({"status": "Inactive"}, {"mode": "Demo"}, {"app_id": ""}, {"secret": ""}):
            with self.subTest(values=values):
                self.accounts = [account__flow_endpoint().update(values)]
                self.call(self.exchange())
                self.assertEqual(self.status(), flow_endpoint.BAD_SIGNATURE)
                self.assert_untouched()

    def test_one_secret_shared_by_two_apps_signs_nothing(self):
        self.accounts = [account__flow_endpoint(), account__flow_endpoint("Cuenta B", "app-b", SECRET)]
        self.call(self.exchange())
        self.assertEqual(self.status(), flow_endpoint.BAD_SIGNATURE)
        self.assert_untouched()

    def test_every_live_account_of_the_signing_app_is_in_scope(self):
        # The signature proves the app; a sibling number of that app with a blank or stale secret
        # still owns its tokens, as for the messages webhook. Another app's or an inactive one's do not.
        self.accounts = [account__flow_endpoint(), account__flow_endpoint("Cuenta A2", secret=""), account__flow_endpoint("Cuenta A3", secret="vieja"),
                         account__flow_endpoint("Cuenta A4").update(status="Inactive"),
                         account__flow_endpoint("Cuenta B", "app-b", "fictional-app-secret-b")]
        self.sent = [("flow-token-of-a2", "Cuenta A2")]
        self.record.flow_token = "flow-token-of-a2"
        self.assertEqual(self.call(self.exchange("flow-token-of-a2")), {"data": {}})
        self.assertEqual(self.record.saves, [True])
        self.assertEqual(self.get_all.call_args.kwargs["filters"]["whatsapp_account"],
                         ["in", ["Cuenta A", "Cuenta A2", "Cuenta A3"]])

    def test_token_the_site_never_sent_is_refused_without_write(self):
        self.record.flow_token = "flow-token-never-sent"
        self.assertIsNone(self.call(self.exchange("flow-token-never-sent")))
        self.assertEqual(self.status(), flow_endpoint.TOKEN_NOT_VALID)
        self.assert_untouched()

    def test_token_sent_by_another_app_is_refused_without_write(self):
        self.record.flow_token = "flow-token-of-b"
        self.call(self.exchange("flow-token-of-b"))  # signed by app A, sent from app B's number
        self.assertEqual(self.status(), flow_endpoint.TOKEN_NOT_VALID)
        self.assert_untouched()
        self.assertEqual(self.get_all.call_args.kwargs["filters"]["whatsapp_account"], ["in", ["Cuenta A"]])

    def test_missing_or_oversized_token_is_refused_without_a_lookup(self):
        for token in (None, "", 7, "x" * (flow_endpoint.TOKEN_MAX + 1)):
            with self.subTest(token=token):
                self.call(self.exchange(token))
                self.assertEqual(self.status(), flow_endpoint.TOKEN_NOT_VALID)
                self.get_all.assert_not_called()
                self.assert_untouched()

    def test_encrypted_payload_is_answered_cannot_decrypt(self):
        body = {"encrypted_flow_data": "c2VjcmV0", "encrypted_aes_key": "a2V5", "initial_vector": "aXY="}
        self.call(body)
        self.assertEqual(self.status(), flow_endpoint.CANNOT_DECRYPT)
        self.assertEqual(self.record.saves, [])
        self.log_error.assert_called_once()
        logged = json.dumps(self.log_error.call_args.kwargs)
        for value in body.values():
            self.assertNotIn(value, logged)

    def test_meta_error_notice_is_acknowledged_without_write(self):
        notice = self.exchange(error="invalid-screen-transition", error_message="pantalla inválida")
        self.assertEqual(self.call(notice), {"data": {"acknowledged": True}})
        self.assertEqual(self.record.saves, [])

    def test_error_log_holds_the_error_class_and_a_token_hash_never_the_body(self):
        self.record.data = "no es json: Ana 5550001111"
        self.call(self.exchange(telefono="5557770000"))
        self.assertEqual(self.status(), 500)
        self.rollback.assert_called_once_with()
        self.log_error.assert_called_once()
        kwargs = self.log_error.call_args.kwargs
        self.assertEqual(kwargs["title"], flow_endpoint.LOG_TITLE)
        digest = hashlib.sha256(TOKEN.encode()).hexdigest()[:16]
        self.assertEqual(kwargs["message"], f"JSONDecodeError; flow_token sha256 {digest}")
        for secret in (TOKEN, "5557770000", "DATOS", "Ana"):
            self.assertNotIn(secret, json.dumps(kwargs))

    def test_save_needs_a_sent_flow_and_a_record(self):
        with patch.object(frappe.db, "exists", self.exists), patch.object(frappe, "get_doc", self.get_doc):
            self.assertIsNone(flow_endpoint.save_flow_data(None, "DATOS", {"a": 1}))
            self.assertIsNone(flow_endpoint.save_flow_data(frappe._dict(flow_token="otro"), "DATOS", {"a": 1}))
            self.assertIsNone(flow_endpoint.save_flow_data(frappe._dict(flow_token=TOKEN), "DATOS", ["a"]))
        self.assertEqual(self.record.saves, [])

    def test_a_site_without_flow_data_doctype_keeps_nothing(self):
        self.exists.side_effect = lambda doctype, filters=None, *a, **k: False if doctype == "DocType" else "WFD-0001"
        self.assertEqual(self.call(self.exchange()), {"data": {}})
        self.assertEqual(self.record.saves, [])
        self.log_error.assert_not_called()

    def test_verify_signature_takes_meta_header_over_raw_bytes(self):
        raw = b'{"action": "ping"}'
        self.assertTrue(flow_endpoint.verify_signature(raw, sign(raw), SECRET))
        self.assertTrue(flow_endpoint.verify_signature(raw.decode(), sign(raw), SECRET))
        self.assertFalse(flow_endpoint.verify_signature(raw, sign(raw).removeprefix("sha256="), SECRET))
        self.assertFalse(flow_endpoint.verify_signature(raw, sign(raw), ""))
        self.assertFalse(flow_endpoint.verify_signature(raw + b" ", sign(raw), SECRET))




class TestSentFlowKeepsItsToken(unittest.TestCase):
    def test_a_generated_flow_token_stays_on_the_message_it_was_sent_with(self):
        flow = frappe._dict(flow_id="1234567890", status="Published", flow_cta="Abrir",
                            screens=[frappe._dict(screen_id="DATOS")])
        doc = WhatsAppMessage({
            "doctype": "WhatsApp Message", "type": "Outgoing", "message_type": "Manual", "content_type": "flow",
            "to": "+5215550001111", "message": "Cuéntanos de tu equipo", "whatsapp_account": "Cuenta A",
            "attach": None, "is_reply": 0, "reply_to_message_id": None, "flow": "Encuesta", "flow_cta": None,
            "flow_screen": None, "flow_token": None,
        })
        with (
            patch.object(coexistence, "assert_sendable"),
            patch.object(frappe, "get_hooks", return_value=[]),
            patch.object(frappe, "get_doc", return_value=flow),
            patch.object(WhatsAppMessage, "notify") as notify,
        ):
            doc.send_outgoing()
        sent = notify.call_args.args[0]["interactive"]["action"]["parameters"]["flow_token"]
        self.assertTrue(doc.flow_token)
        self.assertEqual(sent, doc.flow_token)

    def project(self, token):
        """The transcript row CRM's native outbox writes for an accepted flow send."""
        intent = frappe._dict(provider="WhatsApp", state="Accepted", provider_message_id="wamid.fictional",
                              peer_id="5215550001111")
        payload = {"messaging_product": "whatsapp", "to": "5215550001111", "type": "interactive",
                   "interactive": {"type": "flow", "body": {"text": "Agenda tu cita"}, "action": {
                       "name": "flow", "parameters": {"flow_message_version": "3", "flow_id": "1234567890",
                                                      "flow_cta": "Agendar", "flow_action": "navigate",
                                                      "flow_action_payload": {"screen": "DATOS"},
                                                      "flow_token": token}}}}
        row = Mock()
        with (
            patch.object(frappe.db, "exists", return_value=None),
            patch.object(frappe.db, "has_column", return_value=False),
            patch.object(frappe, "get_doc", return_value=row) as get_doc,
        ):
            native_outbox.project_accepted(intent, payload, name="CRM-INTENT-1", whatsapp_account="Cuenta A")
        row.db_insert.assert_called_once_with()
        return get_doc.call_args.args[0]

    def test_a_native_flow_send_keeps_its_token_on_the_transcript(self):
        values = self.project("cita.0123456789abcdef")
        self.assertEqual((values["content_type"], values["flow_token"]), ("interactive", "cita.0123456789abcdef"))

    def test_a_token_longer_than_the_field_is_sent_but_not_kept(self):
        token = "p" * 120 + "." + "0" * 32
        self.assertNotIn("flow_token", self.project(token))




def echo(mid="wamid.fictional-echo", **values):
    return {"from": "15555550100", "to": "15555550200", "id": mid,
            "timestamp": "1788990000", "type": "text", "text": {"body": "External app response"}, **values}




def echo_payload(*echoes, phone="phone-a", business="waba-a"):
    return {"object": "whatsapp_business_account", "entry": [{"id": business, "changes": [{
        "field": "smb_message_echoes", "value": {"messaging_product": "whatsapp",
        "metadata": {"phone_number_id": phone, "display_phone_number": "+1 (555) 555-0100"},
        "message_echoes": list(echoes) if echoes else [echo()]},
    }]}]}




class TestEchoAtomization(unittest.TestCase):
    def setUp(self):
        self.accounts = [account(), account("b", phone="phone-b")]

    def events(self, data):
        scopes = signature.scope_payload(data, self.accounts, "app-a")
        return [event for scope in scopes for event in webhook.receipt_events(scope)]

    def post(self, data):
        raw = json.dumps(data).encode()
        header = "sha256=" + hmac.new(b"secret-a", raw, hashlib.sha256).hexdigest()
        request = Request(EnvironBuilder(method="POST", data=raw, content_type="application/json",
                          headers={"X-Hub-Signature-256": header}).get_environ())
        with patch.object(frappe, "request", request), patch.object(signature, "_accounts", return_value=self.accounts):
            return webhook.post()

    def test_every_echo_atom_has_exact_account_app_peer_and_original_body(self):
        data = echo_payload(echo(), echo("wamid.second", to="15555550300"))
        events = self.events(data)
        self.assertEqual(len(events), 2)
        for event, original in zip(events, data["entry"][0]["changes"][0]["value"]["message_echoes"]):
            self.assertEqual(event["account_id"], "phone-a")
            self.assertEqual(event["app_id"], "app-a")
            self.assertEqual(event["event_type"], "smb_message_echoes")
            self.assertEqual(event["event_id"], coexistence.echo_identity(original))
            self.assertEqual(event["payload"]["change"]["value"]["message_echoes"], [original])

    def test_reorder_and_split_preserve_atom_identity(self):
        first, second = echo(), echo("wamid.second")
        whole = self.events(echo_payload(first, second))
        split = self.events(echo_payload(second)) + self.events(echo_payload(first))
        self.assertEqual({receipts._prepare(event)["event_key"] for event in whole},
                         {receipts._prepare(event)["event_key"] for event in split})

    def test_same_message_id_other_account_or_peer_has_distinct_identity(self):
        a = self.events(echo_payload())[0]
        b = self.events(echo_payload(phone="phone-b"))[0]
        c = self.events(echo_payload(echo(to="15555550300")))[0]
        self.assertEqual(len({receipts._prepare(event)["event_key"] for event in (a, b, c)}), 3)

    def test_reordered_text_does_not_change_source_identity(self):
        a = self.events(echo_payload())[0]
        b = self.events(echo_payload(echo(text={"body": "different delivery body"}, timestamp="1788990001")))[0]
        self.assertEqual(receipts._prepare(a)["event_key"], receipts._prepare(b)["event_key"])

    def test_invalid_sibling_prevents_any_signed_batch_receipt_write(self):
        data = echo_payload(echo(), echo("wamid.invalid", to="+15555550200"))
        with patch.object(receipts, "record_events") as record:
            with self.assertRaisesRegex(receipts.ReceiptError, "echo_invalid_number"):
                self.post(data)
            record.assert_not_called()

    def test_invalid_later_change_prevents_earlier_normal_message_write(self):
        data = echo_payload(echo(to="unscoped-peer"))
        data["entry"][0]["changes"].insert(0, {"field": "messages", "value": {
            "metadata": {"phone_number_id": "phone-a"},
            "messages": [{"id": "wamid.incoming", "from": "15555550200", "type": "text", "text": {"body": "Hi"}}],
        }})
        with patch.object(receipts, "record_events") as record:
            with self.assertRaises(receipts.ReceiptError):
                self.post(data)
            record.assert_not_called()

    def test_mixed_valid_changes_are_all_passed_to_durable_store(self):
        data = echo_payload(echo(), echo("wamid.second"))
        data["entry"][0]["changes"].append({"field": "messages", "value": {
            "metadata": {"phone_number_id": "phone-a"}, "statuses": [{"id": "wamid.local", "status": "read"}],
        }})
        with patch.object(receipts, "record_events", return_value=["a", "b", "c"]) as record:
            self.assertEqual(self.post(data), ["a", "b", "c"])
        self.assertEqual([event["event_type"] for event in record.call_args.args[0]],
                         ["smb_message_echoes", "smb_message_echoes", "status"])

    def test_business_from_must_match_exact_scoped_metadata_without_phone_merging(self):
        for sender in ("15555550101", "5215555550100", "5555550100"):
            with self.subTest(sender=sender), self.assertRaisesRegex(receipts.ReceiptError, "echo_account_mismatch"):
                self.events(echo_payload(echo(**{"from": sender})))

    def test_foreign_phone_or_waba_rejected_before_echo_ingest(self):
        for data in (echo_payload(phone="foreign-phone"), echo_payload(business="foreign-waba")):
            with self.assertRaises(frappe.PermissionError):
                self.events(data)

    def test_bounded_required_fields_reject_invalid_types(self):
        invalid = (
            {"id": ""}, {"id": "x" * 141}, {"to": True}, {"from": 15555550100},
            {"timestamp": True}, {"timestamp": 1.5}, {"timestamp": "1e9"}, {"timestamp": "999999999999"},
            {"timestamp": "0"}, {"type": "../image"}, {"text": "body"},
            {"text": {"body": "x" * 65537}}, {"text": {"body": 42}},
        )
        for values in invalid:
            with self.subTest(values=list(values)), self.assertRaises(receipts.ReceiptError):
                self.events(echo_payload(echo(**values)))

    def test_echo_collection_must_be_nonempty_bounded_list_of_objects(self):
        for echoes in (None, {}, [], [None], [echo()] * 1001):
            data = echo_payload()
            data["entry"][0]["changes"][0]["value"]["message_echoes"] = echoes
            with self.subTest(kind=type(echoes)), self.assertRaises(receipts.ReceiptError):
                self.events(data)

    def test_media_requires_id_and_bounded_metadata_without_fetching(self):
        for kind in ("image", "audio", "video", "document"):
            valid = echo(type=kind, **{kind: {"id": "media-id", "mime_type": "application/octet-stream"}})
            self.assertEqual(len(self.events(echo_payload(valid))), 1)
            valid[kind]["caption"] = []
            with self.assertRaisesRegex(receipts.ReceiptError, "echo_invalid_media_metadata"):
                self.events(echo_payload(valid))

    def test_echo_array_on_wrong_field_or_mixed_value_is_rejected(self):
        data = echo_payload()
        data["entry"][0]["changes"][0]["field"] = "messages"
        with self.assertRaisesRegex(receipts.ReceiptError, "echo_field_mismatch"):
            self.events(data)
        for key in ("messages", "statuses", "contacts", "history", "state_sync"):
            data = echo_payload()
            data["entry"][0]["changes"][0]["value"][key] = []
            with self.assertRaisesRegex(receipts.ReceiptError, "echo_ambiguous_batch"):
                self.events(data)

    def test_bsp_history_envelope_not_accepted_as_meta(self):
        with self.assertRaises(frappe.PermissionError):
            self.events({"id": "event", "event": "history", "data": {"id": "waba-a"}})




def fixture(name):
    return json.loads(FIXTURES.read_text())[name]




def process_inbound(change, handler=None, live=True):
    """Run the real consumer/hook seam against captured rows; reusable by roundtrips."""
    rows, snapshots = [], []
    account = frappe._dict(name="account-a", token="never-expose-account-token")
    scoped = frappe._dict(change=copy.deepcopy(change), accounts=(account.name,))

    def get_doc(values, name=None):
        if values == "WhatsApp Account":
            assert name == account.name
            return account
        assert isinstance(values, dict)
        assert values["doctype"] in {"WhatsApp Message", "WhatsApp Notification Log"}
        doc = frappe._dict(values)

        def insert(**kwargs):
            assert kwargs == {"ignore_permissions": True}
            if doc.doctype == "WhatsApp Message":
                doc.name = "message-row-" + str(len(rows))
                rows.append(dict(doc))
            return doc

        doc.insert = insert
        return doc

    def get_value(doctype, name, fields=None, as_dict=False):
        assert doctype == "WhatsApp Message"
        if isinstance(name, dict):
            assert name["whatsapp_account"] == account.name
            return next((row["name"] for row in rows if row["message_id"] == name["message_id"]), None)
        assert as_dict
        row = next(row for row in rows if row["name"] == name)
        return frappe._dict({field: row.get(field) for field in fields})

    def committed(snapshot):
        snapshots.append(snapshot.copy())
        return handler(snapshot) if handler else False

    with ExitStack() as stack:
        stack.enter_context(patch.object(frappe, "get_doc", side_effect=get_doc))
        stack.enter_context(patch.object(frappe.db, "get_value", side_effect=get_value))
        for name in ("commit", "rollback", "set_value", "sql"):
            stack.enter_context(patch.object(frappe.db, name, side_effect=AssertionError("Unexpected DB write")))
        stack.enter_context(patch.object(frappe, "get_hooks", return_value=["test.domain.handler"], create=True))
        stack.enter_context(patch.object(frappe, "get_attr", return_value=committed, create=True))
        stack.enter_context(patch.object(webhook_receipts, "incoming_is_live", return_value=live))
        stack.enter_context(patch.object(transport, "raw", side_effect=AssertionError("Unexpected HTTP")))
        stack.enter_context(patch("requests.sessions.Session.request", side_effect=AssertionError("Unexpected HTTP")))
        webhook.process_change(scoped)
    # The fake persistence method is an implementation detail, not row data.
    for row in rows:
        row.pop("insert", None)
    return rows, snapshots




class TestButtonPayloads(unittest.TestCase):
    def test_template_payload_is_lossless_and_visible_label_is_preserved(self):
        change = fixture("template_quick_reply")
        message = change["value"]["messages"][0]
        payload = message["button"]["payload"]
        self.assertGreater(len(payload), 140)
        rows, snapshots = process_inbound(change)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["message"], "Acepto")
        self.assertEqual(rows[0]["button_payload"], payload)
        self.assertEqual(snapshots[0]["message"], "Acepto")
        self.assertEqual(snapshots[0]["button_payload"], payload)
        self.assertEqual(snapshots[0]["reply_to_message_id"], "wamid.outbound-template")
        self.assertTrue(snapshots[0]["is_reply"])
        self.assertEqual(rows[0]["profile_name"], "Fictional Customer")

    def test_interactive_ids_keep_existing_message_contract(self):
        for name, payload in (("interactive_button_reply", "sn:opaque-staff-notice-token"),
                              ("interactive_list_reply", "existing-list-id")):
            with self.subTest(name=name):
                rows, snapshots = process_inbound(fixture(name))
                self.assertEqual(rows[0]["message"], payload)
                self.assertEqual(rows[0]["button_payload"], payload)
                self.assertEqual(rows[0]["content_type"], "button")
                self.assertEqual(snapshots[0]["message"], payload)
                self.assertEqual(snapshots[0]["button_payload"], payload)
                self.assertEqual(snapshots[0]["reply_to_message_id"], rows[0]["reply_to_message_id"])
                self.assertTrue(snapshots[0]["is_reply"])

    def test_old_label_only_template_reply_still_ingests(self):
        change = fixture("template_quick_reply")
        del change["value"]["messages"][0]["button"]["payload"]
        rows, snapshots = process_inbound(change)
        self.assertEqual(rows[0]["message"], "Acepto")
        self.assertIsNone(rows[0]["button_payload"])
        self.assertEqual(snapshots[0]["message"], "Acepto")
        self.assertIsNone(snapshots[0]["button_payload"])

    def test_plain_text_backward_compatibility(self):
        rows, snapshots = process_inbound(fixture("plain_text"))
        self.assertEqual(rows[0]["message"], "Existing text")
        self.assertNotIn("button_payload", rows[0])
        self.assertEqual(snapshots[0]["message"], "Existing text")
        self.assertIsNone(snapshots[0]["button_payload"])
        self.assertIsNone(snapshots[0]["reply_to_message_id"])
        self.assertFalse(snapshots[0]["is_reply"])

    def test_missing_context_id_does_not_interrupt_ingestion(self):
        for context in (None, {}, {"from": "15555550200"}, {"id": None}, {"id": ""},
                        {"forwarded": True}, {"forwarded": False, "id": "wamid.forwarded"}):
            with self.subTest(context=context):
                change = fixture("template_quick_reply")
                change["value"]["messages"][0]["context"] = context
                rows, snapshots = process_inbound(change)
                self.assertEqual(rows[0]["message"], "Acepto")
                self.assertFalse(rows[0]["is_reply"])
                self.assertFalse(snapshots[0]["is_reply"])
                self.assertFalse(snapshots[0]["reply_to_message_id"])

    def test_hook_exposes_account_context_and_preserves_return_contract(self):
        for live in (True, False):
            seen = []

            def handler(snapshot):
                seen.append(snapshot.copy())
                return True

            rows, snapshots = process_inbound(fixture("template_quick_reply"), handler=handler, live=live)
            self.assertEqual(seen, snapshots)
            snapshot = seen[0]
            self.assertEqual(snapshot["name"], rows[0]["name"])
            self.assertEqual(snapshot["whatsapp_account"], "account-a")
            self.assertEqual(snapshot["phone_id"], "phone-a")
            self.assertEqual(snapshot["from"], "15555550100")
            self.assertEqual(snapshot["live"], live)
            self.assertNotIn("token", snapshot)
            self.assertNotIn("never-expose-account-token", repr(snapshot))

    def test_hook_claim_return_and_provider_fallback(self):
        message = fixture("template_quick_reply")["value"]["messages"][0]
        with patch.object(frappe.db, "get_value", return_value=None), \
                patch.object(webhook_receipts, "incoming_is_live", return_value=True), \
                patch.object(webhook_receipts, "incoming_committed", return_value=True) as committed:
            claimed = webhook._incoming_extension(message, frappe._dict(name="account-a"), "phone-a")
        self.assertTrue(claimed)
        snapshot = committed.call_args.args[0]
        self.assertEqual(snapshot["message"], "Acepto")
        self.assertEqual(snapshot["button_payload"], message["button"]["payload"])
        self.assertEqual(snapshot["reply_to_message_id"], "wamid.outbound-template")
        self.assertTrue(snapshot["is_reply"])

    def test_schema_has_untruncated_read_only_payload(self):
        path = Path(__file__).resolve().parents[1] / "frappe_whatsapp" / "frappe_whatsapp" / "doctype" / "whatsapp_message" / "whatsapp_message.json"
        schema = json.loads(path.read_text())
        field = next(field for field in schema["fields"] if field["fieldname"] == "button_payload")
        self.assertEqual(field["fieldtype"], "Long Text")
        self.assertEqual(field["read_only"], 1)
        self.assertIn("button_payload", schema["field_order"])




class TestTemplateTransport(unittest.TestCase):
    def setUp(self):
        self.template = frappe._dict(
            name="unit-document", actual_name="unit_document", template_name="unit_document",
            language_code="es_MX", template="Documento para {{1}}", sample_values="Sample",
            header_type="DOCUMENT", sample="/files/sample.pdf", buttons=[],
        )
        self.account = frappe._dict(name="unit-account", url="https://graph.facebook.com", version="v23.0", phone_id="991122")
        self.account.get_password = Mock(return_value="fake-token")
        self.reference = Mock()
        self.load = self.enterContext(patch.object(frappe, "get_doc", side_effect=self.get_doc))
        self.enterContext(patch.object(frappe.utils, "get_url", return_value="https://shop.example.test"))
        self.files = self.enterContext(patch.object(frappe.db, "get_value", return_value=None))
        self.enterContext(patch.object(frappe, "get_installed_apps", return_value=[]))
        self.enterContext(patch.object(frappe, "get_hooks", return_value=[]))
        self.enterContext(patch.object(frappe, "flags", frappe._dict()))
        self.api = self.enterContext(patch.object(transport, "api", return_value={"messages": [{"id": "wamid.document-send"}]}))
        self.raw = self.enterContext(patch.object(transport, "raw"))
        self.resolve = self.enterContext(patch.object(template_vars, "resolve", return_value=SimpleNamespace(ok=True, values={"1": "Ana"})))
        self.check = self.enterContext(patch.object(template_vars, "check_values", return_value=SimpleNamespace(ok=True, values={"1": "Explicit"})))

    def get_doc(self, doctype, name=None, **kwargs):
        return {"WhatsApp Templates": self.template, "WhatsApp Account": self.account, "Quotation": self.reference}[doctype]

    def message(self, **extra):
        doc = WhatsAppMessage.__new__(WhatsAppMessage)
        doc.__dict__.update(dict(
            doctype="WhatsApp Message", type="Outgoing", to="+15550194001", template=self.template.name,
            whatsapp_account=self.account.name, content_type="text", message_type="Template",
            message_id=None, message="", attach="https://cdn.example.test/COT-1.pdf?signature=opaque",
            body_param=None, reference_doctype="Quotation", reference_name="COT-1", product_catalog_json=None,
            buttons="{}", is_reply=False, reply_to_message_id=None, flags=frappe._dict(),
        ))
        doc.__dict__.update(extra)
        return doc

    def sent(self):
        return json.loads(self.api.call_args.kwargs["data"])

    def header(self):
        return next(c for c in self.sent()["template"]["components"] if c["type"] == "header")["parameters"][0]["document"]

    def local_files(self, *, private=False, size=128, signature=b"%PDF-", filename="COT-1.pdf"):
        prefix = "/private/files/" if private else "/files/"
        self.enterContext(patch.object(frappe, "get_site_path", side_effect=lambda *parts: str(Path("/fictional/site").joinpath(*parts))))
        self.enterContext(patch.object(Path, "is_file", return_value=True))
        self.enterContext(patch.object(Path, "stat", return_value=SimpleNamespace(st_size=size)))
        self.enterContext(patch.object(Path, "open", mock_open(read_data=signature)))
        self.files.return_value = filename
        return prefix + "random-token.pdf"

    def test_external_link_filename_body_and_no_upload(self):
        doc = self.message()
        doc.send_template()
        self.assertEqual(self.header(), {"link": doc.attach, "filename": "COT-1.pdf"})
        self.assertEqual(self.sent()["template"]["language"], {"code": self.template.language_code})
        self.assertEqual(self.sent()["template"]["components"][0]["parameters"], [{"type": "text", "text": "Ana"}])
        self.resolve.assert_called_once_with(self.template.name, self.reference)
        self.raw.assert_not_called()

    def test_real_upload_helper_sends_document_even_when_content_type_is_text(self):
        attach = self.local_files()
        self.enterContext(patch("os.path.exists", return_value=True))
        self.enterContext(patch("os.path.getsize", return_value=128))
        self.enterContext(patch("builtins.open", mock_open(read_data=b"%PDF-1.4")))
        self.raw.return_value.json.return_value = {"id": "uploaded-pdf"}
        self.message(attach=attach.replace(".pdf", ".bin")).send_template()
        self.assertEqual(self.header(), {"id": "uploaded-pdf", "filename": "COT-1.pdf"})
        self.assertEqual(self.raw.call_args.args[:2], (self.account, "POST"))
        self.assertEqual(self.raw.call_args.kwargs["data"]["type"], "application/pdf")
        self.assertTrue(self.raw.call_args.args[2].endswith("/991122/media"))

    def test_private_upload_failure_never_becomes_a_public_link(self):
        doc = self.message(attach=self.local_files(private=True))
        with patch.object(WhatsAppMessage, "_upload_local_media", return_value=(None, "document")):
            with self.assertRaisesRegex(frappe.ValidationError, "PDF privado.*Vuelve a intentar"):
                doc.send_template()
        self.api.assert_not_called()

    def test_public_upload_failure_keeps_legacy_link_fallback(self):
        doc = self.message(attach=self.local_files())
        with patch.object(WhatsAppMessage, "_upload_local_media", return_value=(None, "document")):
            doc.send_template()
        self.assertEqual(self.header(), {"link": "https://shop.example.test" + doc.attach, "filename": "COT-1.pdf"})

    def test_signed_print_url_has_explicit_filename(self):
        doc = self.message(attach="/api/method/frappe.utils.print_format.download_pdf?name=COT-1&key=opaque", attach_filename="COT-1.pdf")
        doc.send_template()
        self.assertEqual(self.header(), {"link": "https://shop.example.test" + doc.attach, "filename": "COT-1.pdf"})

    def test_missing_and_invalid_documents_fail_before_any_meta_request(self):
        for attach in (None, "", "https://cdn.example.test/file.docx", "file:///secret.pdf", "//cdn.example.test/a.pdf", "https://user:secret@cdn.example.test/a.pdf", "https://cdn .example.test/a.pdf"):
            with self.subTest(attach=attach), self.assertRaises(frappe.ValidationError):
                self.message(attach=attach).send_template()
        self.raw.assert_not_called()
        self.api.assert_not_called()

    def test_public_file_with_spaces_has_encoded_fallback_link(self):
        attach = self.local_files().replace("random-token", "Mi documento")
        with patch.object(WhatsAppMessage, "_upload_local_media", return_value=(None, "document")):
            self.message(attach=attach).send_template()
        self.assertEqual(self.header()["link"], "https://shop.example.test/files/Mi%20documento.pdf")

    def test_missing_local_file_non_pdf_oversize_and_traversal_fail_before_upload(self):
        attach = self.local_files()
        with patch.object(Path, "is_file", return_value=False), self.assertRaisesRegex(frappe.ValidationError, "ya no está disponible"):
            self.message(attach=attach).send_template()
        with patch.object(Path, "open", mock_open(read_data=b"wrong")), self.assertRaisesRegex(frappe.ValidationError, "PDF válido"):
            self.message(attach=attach).send_template()
        with patch.object(Path, "stat", return_value=SimpleNamespace(st_size=WhatsAppMessage.MAX_DOCUMENT_BYTES + 1)), self.assertRaisesRegex(frappe.ValidationError, "100 MB"):
            self.message(attach=attach).send_template()
        with self.assertRaisesRegex(frappe.ValidationError, "ya no está disponible"):
            self.message(attach="/files/../../secret.pdf").send_template()
        self.raw.assert_not_called()
        self.api.assert_not_called()

    def test_same_site_absolute_attachment_uploads_and_preserves_display_filename(self):
        attach = self.local_files(private=True)
        with patch.object(WhatsAppMessage, "_upload_local_media", return_value=("private-pdf", "document")) as upload:
            self.message(attach="https://shop.example.test" + attach, attach_filename="Folio.pdf").send_template()
        upload.assert_called_once_with(send_as="document", attach=attach, mime_type="application/pdf")
        self.assertEqual(self.header(), {"id": "private-pdf", "filename": "Folio.pdf"})

    def test_explicit_body_values_use_existing_contract(self):
        self.message(body_param='{"1":"Explicit"}').send_template()
        self.check.assert_called_once_with(self.template.name, {"1": "Explicit"})
        self.resolve.assert_not_called()
        self.assertEqual(json.loads(self.api.call_args.kwargs["data"])["template"]["components"][0]["parameters"][0]["text"], "Explicit")

    def test_missing_body_value_stops_before_upload_or_send(self):
        self.resolve.return_value = SimpleNamespace(ok=False, reason=lambda: "Falta el folio. Completa el documento.")
        with self.assertRaisesRegex(frappe.ValidationError, "Falta el folio"):
            self.message().send_template()
        self.api.assert_not_called()
        self.raw.assert_not_called()

    def test_partial_quick_reply_overrides_static_and_dynamic_buttons_keep_indices(self):
        self.template.buttons = [frappe._dict(button_type="Visit Website", url_type="Static"),
                                 frappe._dict(button_type="Quick Reply", button_label="Acepto"),
                                 frappe._dict(button_type="Quick Reply", button_label="Tengo dudas"),
                                 frappe._dict(button_type="Visit Website", url_type="Dynamic", website_url="url")]
        self.reference.get_formatted.return_value = "opaque-link"
        self.message(buttons=json.dumps([{"index": 1, "payload": "doc:opaque-signed-token"}])).send_template()
        buttons = [c for c in self.sent()["template"]["components"] if c["type"] == "button"]
        self.assertEqual([(b["index"], b["sub_type"]) for b in buttons], [("1", "quick_reply"), ("2", "quick_reply"), ("3", "url")])
        self.assertEqual(buttons[0]["parameters"], [{"type": "payload", "payload": "doc:opaque-signed-token"}])
        self.assertEqual(buttons[1]["parameters"][0]["payload"], "Tengo dudas")

    def test_mpm_offset_is_final_meta_index(self):
        self.template.buttons = [frappe._dict(button_type="Quick Reply", button_label="Confirmo")]
        self.message(product_catalog_json='{"thumbnail_product_retailer_id":"SKU"}', buttons=[{"index": "1", "payload": "sn:opaque"}]).send_template()
        buttons = [c for c in self.sent()["template"]["components"] if c["type"] == "button"]
        self.assertEqual([b["index"] for b in buttons], ["0", "1"])
        self.assertEqual(buttons[1]["parameters"][0]["payload"], "sn:opaque")

    def test_bad_button_payloads_fail_before_upload_or_meta_send(self):
        self.template.buttons = [frappe._dict(button_type="Quick Reply", button_label="Acepto")]
        invalid = ['{', {"0": "doc:opaque"}, [{"index": True, "payload": "x"}], [{"index": 1, "payload": "x"}],
                   [{"index": 0, "payload": ""}], [{"index": 0, "payload": "x" * 129}],
                   [{"index": 0, "payload": "x\n"}], [{"index": 0, "payload": "x"}, {"index": 0, "payload": "y"}]]
        for buttons in invalid:
            with self.subTest(buttons=buttons), self.assertRaises(frappe.ValidationError):
                self.message(buttons=buttons).send_template()
        self.api.assert_not_called()
        self.raw.assert_not_called()

    def test_existing_text_and_image_template_sends_need_no_document(self):
        for header_type in (None, "IMAGE"):
            self.template.header_type = header_type
            self.message(attach=None).send_template()
        self.assertEqual(next(c for c in self.sent()["template"]["components"] if c["type"] == "header")["parameters"][0],
                         {"type": "image", "image": {"link": "https://shop.example.test/files/sample.pdf"}})
        self.raw.assert_not_called()

    def test_native_handoff_freezes_document_and_payload_and_avoids_direct_message_http(self):
        self.template.buttons = [frappe._dict(button_type="Quick Reply", button_label="Acepto")]
        bridge = types.ModuleType("crm.api.outbox_bridge")
        bridge.governing_conversation = Mock(return_value="conversation")
        bridge.queue_transcript = Mock()
        bridge.requeue_transcript = Mock(return_value=False)
        modules = {"crm": types.ModuleType("crm"), "crm.api": types.ModuleType("crm.api"), "crm.api.outbox_bridge": bridge}
        with patch.dict(sys.modules, modules), patch.object(frappe, "get_installed_apps", return_value=["crm"]), \
                patch.object(frappe.db, "savepoint"), patch.object(frappe.db, "release_savepoint"):
            doc = self.message(buttons=[{"index": 0, "payload": "doc:opaque"}])
            # A first send (before insert) freezes the transcript; a re-send would requeue instead.
            doc.is_new = Mock(return_value=True)
            doc.send_template()
            frozen = copy.deepcopy(doc.flags.native_transcript[1])
            doc.name = "WA-UNIT"
            doc.after_insert()
        self.assertEqual(doc.status, "Queued")
        self.assertIsNone(doc.message_id)
        self.api.assert_not_called()
        self.assertEqual(bridge.queue_transcript.call_args.args[2], frozen)
        self.assertEqual(json.loads(native_outbox.validate_payload(frozen, account_id=self.account.phone_id, peer_id="15550194001")), frozen)

    def test_send_template_entry_point_checks_reference_read_before_saving(self):
        outgoing = Mock()
        with patch.object(frappe, "get_doc", side_effect=[self.reference, outgoing]):
            send_template("15550194001", "Quotation", "COT-1", self.template.name, attach="https://cdn.example.test/a.pdf", buttons=[{"index": 0, "payload": "opaque"}])
        self.reference.check_permission.assert_called_once_with("read")
        outgoing.save.assert_called_once_with()
        self.reference.check_permission.side_effect = frappe.PermissionError("Sin permiso")
        with patch.object(frappe, "get_doc", return_value=self.reference) as load, self.assertRaises(frappe.PermissionError):
            send_template("15550194001", "Quotation", "COT-1", self.template.name)
        self.assertEqual(load.call_count, 1)

    def test_template_button_payload_roundtrip_reaches_domain_hook_unchanged(self):

        self.template.buttons = [frappe._dict(button_type="Quick Reply", button_label="Acepto")]
        for prefix in ("sn:", "doc:"):
            with self.subTest(prefix=prefix):
                token = prefix + "opaque-record-token.with-signature"
                doc = self.message(buttons=[{"index": 0, "payload": token}])
                doc.send_template()
                outbound = next(c for c in self.sent()["template"]["components"] if c["type"] == "button")
                change = fixture("template_quick_reply")
                inbound = change["value"]["messages"][0]
                inbound["button"]["payload"] = outbound["parameters"][0]["payload"]
                inbound["context"]["id"] = doc.message_id
                inbound["from"] = self.sent()["to"]
                rows, snapshots = process_inbound(change)
                self.assertEqual(rows[0]["button_payload"], token)
                self.assertEqual(snapshots[0]["button_payload"], token)
                self.assertEqual(snapshots[0]["reply_to_message_id"], doc.message_id)
                self.assertEqual(snapshots[0]["from"], self.sent()["to"])
                self.assertEqual(rows[0]["message"], "Acepto")

    def test_legacy_freeform_document_upload_keeps_no_argument_helper_contract(self):
        doc = self.message(message_type="Manual", content_type="document", message="Tu documento", attach="https://cdn.example.test/COT-1.pdf")
        with patch("frappe_whatsapp.coexistence.assert_sendable"), \
                patch.object(WhatsAppMessage, "_upload_local_media", return_value=("freeform-media", "document")) as upload:
            doc.send_outgoing()
        upload.assert_called_once_with()
        self.assertEqual(self.sent()["document"], {"id": "freeform-media", "caption": "Tu documento", "filename": "COT-1.pdf"})




class Row:
    def __init__(self):
        self.status = "sent"
        self.failure_reason = "stale"
        self.saved = False

    def save(self, ignore_permissions=False):
        self.saved = True




class TestRecipientSpellings(unittest.TestCase):
    def test_a_mexican_mobile_is_known_by_both_spellings(self):
        self.assertEqual(webhook._recipient_spellings(REPORTED), [REPORTED, DIALLED])
        self.assertEqual(webhook._recipient_spellings(DIALLED), [DIALLED, REPORTED])

    def test_every_other_recipient_keeps_exactly_one_spelling(self):
        # Neither a dialled 52 + 10 nor a reported 521 + 10: another country, a
        # short or long number, and anything that is not plain digits.
        for value in (REPORTED + "1", "15550001111", "5255500011", "", "52x5550001111", "5215550001111 "):
            with self.subTest(value=value):
                self.assertEqual(webhook._recipient_spellings(value), [value])




class TestStatusLookup(unittest.TestCase):
    """The row lookup `_apply_message_status` runs on the signed-receipt path."""

    def apply(self, recipient_id, stored_to):
        entry = {"id": "wamid.receipt-fixture", "status": "delivered", "recipient_id": recipient_id}
        self.row, self.looked_up = Row(), []

        def get_value(doctype, filters=None, *args, **kwargs):
            self.looked_up.append(filters["to"])
            return "wm-fixture" if filters["to"] == stored_to else None

        with patch.dict(frappe.flags, {"meta_webhook_receipt": "receipt-fixture"}, clear=False), \
                patch("frappe_whatsapp.delivery.fold_native_delivery", return_value={"matched": False}), \
                patch.object(frappe.db, "get_value", side_effect=get_value), \
                patch.object(frappe, "get_doc", return_value=self.row):
            webhook._apply_message_status(entry, ["Doco Ventas"])

    def test_the_row_that_stored_the_dialled_number_is_found_and_updated(self):
        self.apply(REPORTED, DIALLED)
        self.assertEqual(self.looked_up, [REPORTED, DIALLED])
        self.assertEqual((self.row.status, self.row.failure_reason, self.row.saved), ("delivered", None, True))

    def test_the_reported_spelling_wins_when_a_row_carries_it(self):
        self.apply(REPORTED, REPORTED)
        self.assertEqual(self.looked_up, [REPORTED])
        self.assertEqual((self.row.status, self.row.saved), ("delivered", True))

    def test_another_number_is_still_not_this_recipient(self):
        with self.assertRaises(ReceiptError) as caught:
            self.apply(OTHER, DIALLED)
        self.assertEqual(caught.exception.reason, "message_not_found")
        self.assertEqual((self.row.status, self.row.saved), ("sent", False))




def accepted(contact, message_id="wamid.echo-fixture"):
    return Response(payload={"messaging_product": "whatsapp", "contacts": [contact], "messages": [{"id": message_id}]})




class TestClassifyEcho(unittest.TestCase):
    def classify(self, contact, peer=SENT):
        response = accepted(contact)
        return native_outbox._classify(response, peer, time.monotonic() + 30)

    def test_exact_echo_accepts_the_canonical_id(self):
        self.assertEqual(self.classify({"input": SENT, "wa_id": CANONICAL}),
                         {"state": "Accepted", "provider_message_id": "wamid.echo-fixture"})

    def test_matching_id_without_echo_is_still_accepted(self):
        self.assertEqual(self.classify({"wa_id": SENT})["state"], "Accepted")

    def test_without_echo_a_different_id_proves_nothing(self):
        with self.assertRaises(ValueError):
            self.classify({"wa_id": CANONICAL})

    def test_echo_of_another_number_is_not_our_recipient(self):
        for contact in ({"input": OTHER__wa_id_echo, "wa_id": CANONICAL}, {"input": CANONICAL, "wa_id": CANONICAL},
                        {"input": "+" + SENT, "wa_id": CANONICAL}):
            with self.subTest(contact=contact), self.assertRaises(ValueError):
                self.classify(contact)

    def test_echo_never_launders_a_malformed_id(self):
        for wa_id in (None, "", "521-555", "wamid.x", 5215550001111, "5" * 41):
            contact = {"input": SENT} if wa_id is None else {"input": SENT, "wa_id": wa_id}
            with self.subTest(wa_id=wa_id), self.assertRaises(ValueError):
                self.classify(contact)




class TestLegacyTransportEcho(unittest.TestCase):
    """The legacy path every automatic notice (e.g. «orden recibida») takes."""

    def setUp(self):
        self.account = frappe._dict(name="fictional-echo-account", phone_id="9941001", version="v23.0",
                                    mode="Live", status="Active")
        self.account.get_password = Mock(return_value="fictional-token")
        self.url = "https://graph.facebook.com/v23.0/9941001/messages"
        self.enterContext(patch.object(frappe, "flags", frappe._dict()))
        self.enterContext(patch.object(frappe, "get_installed_apps", return_value=[]))
        self.enterContext(patch.object(transport, "resolve_account", return_value=self.account))
        self.enterContext(patch.object(frappe.db, "get_values", return_value=[self.account]))
        self.http = self.enterContext(patch.object(transport.requests, "request"))
        self.enterContext(patch.object(transport, "make_post_request", side_effect=AssertionError("old helper")))
        self.enterContext(patch.object(frappe, "log_error", side_effect=AssertionError("no error log for a delivery")))

    def send(self, to=SENT):
        body = {"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": "Tu orden fue recibida"}}
        return transport.api(self.account, "POST", self.url, data=json.dumps(body))

    def test_canonical_answer_is_a_success_with_the_provider_id(self):
        self.http.return_value = accepted({"input": SENT, "wa_id": CANONICAL}, "wamid.orden-recibida")
        result = self.send()
        self.assertEqual(result["messages"][0]["id"], "wamid.orden-recibida")
        self.assertEqual(result["contacts"], [{"input": SENT, "wa_id": SENT}])
        self.assertEqual(self.http.call_count, 1)
        self.assertTrue(self.http.return_value.closed)

    def test_unproven_recipient_raises_unknown_not_failed(self):
        for contact in ({"wa_id": CANONICAL}, {"input": OTHER__wa_id_echo, "wa_id": CANONICAL}):
            with self.subTest(contact=contact):
                self.http.return_value = accepted(contact)
                with self.assertRaises(legacy_outbox.LegacyMessageError) as raised:
                    self.send()
                self.assertEqual((raised.exception.reason_code, raised.exception.outcome),
                                 ("provider_response_uncertain", "Unknown"))
                self.assertEqual(frappe.flags.integration_request.json(),
                                 {"error": {"message": "provider_response_uncertain"}})
