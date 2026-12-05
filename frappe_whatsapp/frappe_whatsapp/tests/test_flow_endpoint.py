"""The WhatsApp Flows endpoint answers only POSTs Meta signed, and writes only for a token this site sent.

TestFlowEndpointSignature needs no site (the bench-free suite collects it); every Frappe call is
a double, and each refusal proves the write and the Error Log were never reached.
TestFlowEndpointOnSite runs the same requests through Frappe's request handler on a test site
(whitelisting, the POST-only rule, real records).
"""

import ast
import hashlib
import hmac
import inspect
import json
import unittest
from unittest.mock import Mock, patch

import frappe
from frappe.tests import IntegrationTestCase
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from frappe_whatsapp import coexistence, native_outbox
from frappe_whatsapp.frappe_whatsapp.api import flow_endpoint
from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_message.whatsapp_message import WhatsAppMessage
from frappe_whatsapp.utils import signature

METHOD = "frappe_whatsapp.frappe_whatsapp.api.flow_endpoint.handle_flow_request"
SECRET = "fictional-app-secret-a"
TOKEN = "flow-token-sent-0001"


def sign(raw, secret=SECRET):
    return "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


class Account(frappe._dict):
    def get_password(self, field, **kwargs):
        return self.secret


def account(name="Cuenta A", app="app-a", secret=SECRET, **values):
    return Account(name=name, app_id=app, secret=secret, status="Active", mode="Live", **values)


class FlowData:
    """A WhatsApp Flow Data record: its saves are the endpoint's only write."""

    def __init__(self, flow_token, data):
        self.name, self.flow_token, self.data, self.last_screen = "WFD-0001", flow_token, data, None
        self.saves = []

    def save(self, ignore_permissions=False):
        self.saves.append(ignore_permissions)


class TestFlowEndpointSignature(unittest.TestCase):
    def setUp(self):
        self.accounts = [account(), account("Cuenta B", "app-b", "fictional-app-secret-b")]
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
                self.accounts = [account().update(values)]
                self.call(self.exchange())
                self.assertEqual(self.status(), flow_endpoint.BAD_SIGNATURE)
                self.assert_untouched()

    def test_one_secret_shared_by_two_apps_signs_nothing(self):
        self.accounts = [account(), account("Cuenta B", "app-b", SECRET)]
        self.call(self.exchange())
        self.assertEqual(self.status(), flow_endpoint.BAD_SIGNATURE)
        self.assert_untouched()

    def test_every_live_account_of_the_signing_app_is_in_scope(self):
        # The signature proves the app; a sibling number of that app with a blank or stale secret
        # still owns its tokens, as for the messages webhook. Another app's or an inactive one's do not.
        self.accounts = [account(), account("Cuenta A2", secret=""), account("Cuenta A3", secret="vieja"),
                         account("Cuenta A4").update(status="Inactive"),
                         account("Cuenta B", "app-b", "fictional-app-secret-b")]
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


class TestFlowEndpointOnSite(IntegrationTestCase):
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
