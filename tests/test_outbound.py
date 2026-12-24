"""Frozen WA gateway: fake provider only, no live sends or database writes."""


import copy
import json
import sys
import types
import unittest
from unittest.mock import Mock, patch

import frappe

from frappe_whatsapp import native_outbox as gateway
from frappe_whatsapp.frappe_whatsapp.tests.fakes import Response

import pathlib
import re

from frappe_whatsapp import transport

_GRAPH = "https://graph.facebook.com"

from frappe_whatsapp import utils, window
from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_message.whatsapp_message import (
	WhatsAppMessage,
	send_template,
)

NOW = 1_800_000_000

from frappe_whatsapp import coexistence
from frappe_whatsapp.frappe_whatsapp.doctype.bulk_whatsapp_message.bulk_whatsapp_message import BulkWhatsAppMessage

PEER = "5215550001111"

from frappe_whatsapp import legacy_outbox, native_signals

ACCOUNT_ID = "9941001"
PEER__native_signals = "5216691234567"
WAMID = "wamid.customer-fixture"
URL = f"https://graph.facebook.com/v23.0/{ACCOUNT_ID}/messages"


DOC = types.SimpleNamespace(doctype="Contact", name="CONT-0001")




class TestNativeOutbox(unittest.TestCase):
    def setUp(self):
        self.intent = frappe._dict(name="frozen-intent", provider="WhatsApp", account_id="111001", peer_id="5215550001111")
        self.payload = {"messaging_product": "whatsapp", "to": self.intent.peer_id, "type": "text", "text": {"body": "Frozen message"}}
        self.row = frappe._dict(name="exact-account", phone_id=self.intent.account_id, status="Active", mode="Live", version="v23.0")
        self.account = frappe._dict(self.row)
        self.account.get_password = Mock(return_value="fictional-exact-token")
        self.authority = Mock()
        core = types.ModuleType("crm.api.outbox")
        core.require_dispatch = self.authority
        self._start(patch.dict(sys.modules, {"crm.api.outbox": core}))
        self.lookup = self._start(patch.object(frappe.db, "get_values", return_value=[self.row]))
        self.load = self._start(patch.object(frappe, "get_doc", return_value=self.account))
        self.post = self._start(patch.object(gateway.transport, "raw", return_value=self.success()))
        self.log = self._start(patch.object(frappe, "log_error"))

    def _start(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def success(self, peer=None, message_id="wamid.real-fixture"):
        return Response(payload={"messaging_product": "whatsapp", "contacts": [{"input": peer or self.intent.peer_id, "wa_id": peer or self.intent.peer_id}], "messages": [{"id": message_id}]})

    def send(self):
        result = gateway.send_frozen(self.intent, self.payload)
        self.log.assert_not_called()
        return result

    def assert_blocked(self, reason="frozen_payload_invalid"):
        self.assertEqual(self.send(), {"state": "Blocked", "reason_code": reason, "retryable": False})
        self.post.assert_not_called()

    def test_authority_is_first_and_denied_context_cannot_resolve_or_send(self):
        self.authority.side_effect = PermissionError("secret request body")
        self.payload = object()
        self.assert_blocked("dispatch_authority_required")
        self.lookup.assert_not_called()
        self.load.assert_not_called()
        self.authority.assert_called_once_with(self.intent.name, "WhatsApp", self.intent.account_id, self.intent.peer_id, payload=self.payload)

    def test_authority_receives_exact_payload_and_can_deny_changed_body(self):
        frozen = copy.deepcopy(self.payload)
        def authorize(name, provider, account, peer, *, payload):
            if payload != frozen:
                raise PermissionError()
        self.authority.side_effect = authorize
        self.payload["text"]["body"] = "caller replacement"
        self.assert_blocked("dispatch_authority_required")
        self.lookup.assert_not_called()

    def test_creation_validator_is_pure_and_returns_canonical_bytes(self):
        original = copy.deepcopy(self.payload)
        encoded = gateway.validate_payload(self.payload, account_id=self.intent.account_id, peer_id=self.intent.peer_id)
        reordered = dict(reversed(list(self.payload.items())))
        self.assertEqual(encoded, gateway.validate_payload(reordered, account_id=self.intent.account_id, peer_id=self.intent.peer_id))
        self.assertEqual(json.loads(encoded), original)
        self.assertEqual(self.payload, original)
        self.lookup.assert_not_called()
        self.load.assert_not_called()
        self.post.assert_not_called()
        self.authority.assert_not_called()

    def test_creation_validator_raises_only_static_value_error_for_invalid_shapes(self):
        for payload in (None, {"type": []}, {"type": "text", "to": "secret invalid recipient"}):
            with self.assertRaisesRegex(ValueError, "^frozen_payload_invalid$"):
                gateway.validate_payload(payload, account_id=self.intent.account_id, peer_id=self.intent.peer_id)
        self.lookup.assert_not_called()
        self.post.assert_not_called()

    def test_absent_core_api_denies_without_fallback(self):
        with patch.dict(sys.modules, {"crm.api.outbox": None}):
            self.assert_blocked("dispatch_authority_required")
        self.lookup.assert_not_called()

    def test_forged_document_and_receipt_flags_do_not_grant_authority(self):
        self.authority.side_effect = PermissionError()
        self.intent.flags = frappe._dict(ignore_permissions=True, native_outbox=True)
        with patch.object(frappe, "flags", frappe._dict(meta_webhook_receipt="external-receipt", native_outbox=True)):
            self.assert_blocked("dispatch_authority_required")

    def test_exact_account_header_frozen_bytes_and_one_bounded_post(self):
        result = self.send()
        self.assertEqual(result, {"state": "Accepted", "provider_message_id": "wamid.real-fixture"})
        self.lookup.assert_called_once_with("WhatsApp Account", {"phone_id": self.intent.account_id},
            ["name", "phone_id", "status", "mode", "version"], as_dict=True, for_update=True)
        self.load.assert_called_once_with({"doctype": "WhatsApp Account", **self.row})
        self.account.get_password.assert_called_once_with("token", raise_exception=False)
        self.post.assert_called_once()
        args, kwargs = self.post.call_args
        self.assertIs(args[0], self.account)
        self.assertEqual(args[1:], ("POST", "https://graph.facebook.com/v23.0/111001/messages"))
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer fictional-exact-token")
        self.assertEqual(kwargs["timeout"], (5, 20))
        self.assertIs(kwargs["allow_redirects"], False)
        self.assertIs(kwargs["stream"], True)
        self.assertEqual(json.loads(kwargs["data"]), self.payload)
        self.assertIsInstance(kwargs["data"], bytes)
        self.assertNotIn(b"fictional-exact-token", kwargs["data"])
        self.assertTrue(self.post.return_value.closed)

    def test_mutation_after_serialization_cannot_change_submitted_body(self):
        original = copy.deepcopy(self.payload)
        def attempt(*args, **kwargs):
            self.payload["text"]["body"] = "later edit"
            self.assertEqual(json.loads(kwargs["data"]), original)
            return self.success()
        self.post.side_effect = attempt
        self.assertEqual(self.send()["state"], "Accepted")

    def test_recipient_product_account_and_provider_mismatch_block_before_lookup(self):
        cases = [({"to": "+5215550001111"}, {}), ({"to": "5215550001112"}, {}),
            ({"messaging_product": "messenger"}, {}), ({}, {"account_id": "111001/../other"}),
            ({}, {"peer_id": 5215550001111}), ({}, {"provider": "Instagram"})]
        for payload, intent in cases:
            with self.subTest(payload=payload, intent=intent):
                original_payload, original_intent = copy.deepcopy(self.payload), copy.copy(self.intent)
                self.payload.update(payload)
                self.intent.update(intent)
                self.assert_blocked()
                self.payload, self.intent = original_payload, original_intent
        self.lookup.assert_not_called()

    def test_arbitrary_callback_status_and_extra_content_are_rejected(self):
        for addition in ({"biz_opaque_callback_data": "unverified"}, {"status": "read"},
                         {"access_token": "secret"}, {"image": {"id": "other"}}):
            with self.subTest(addition=addition):
                self.payload.update(addition)
                self.assert_blocked()
                for key in addition:
                    self.payload.pop(key)

    def test_malformed_shapes_unknown_types_and_large_body_are_blocked(self):
        original = copy.deepcopy(self.payload)
        for value in (None, [], "text", {"body": ""}, {"body": "x" * 4097}, {"body": "safe", "preview_url": 1}):
            self.payload["text"] = value
            self.assert_blocked()
        self.payload = original
        self.payload["type"] = "contacts"
        self.assert_blocked()

    def test_cycle_depth_and_total_json_budget_fail_before_http(self):
        cycle = {}
        cycle["cycle"] = cycle
        for data in (cycle, {"x": "x" * 65537}, {"x": [0] * 101}):
            self.payload = data
            self.assert_blocked()
        self.payload = {"messaging_product": "whatsapp", "to": self.intent.peer_id, "type": "template",
            "template": {"name": "large", "language": {"code": "es_MX"}, "components": [
                {"type": "body", "parameters": [{"type": "text", "text": "a" * 30000} for _ in range(10)]}]}}
        self.assert_blocked()

    def test_missing_ambiguous_inactive_demo_and_changed_account_block(self):
        for rows in ([], [self.row, self.row]):
            self.lookup.return_value = rows
            self.assert_blocked("account_configuration_invalid")
        for change in ({"status": "Inactive"}, {"mode": "Demo"}, {"mode": None}, {"phone_id": "other"},
                       {"version": "v23.0/other"}, {"version": None}):
            self.lookup.return_value = [frappe._dict({**self.row, **change})]
            self.assert_blocked("account_configuration_invalid")

    def test_missing_or_unsafe_token_never_attempts_http(self):
        for token in (None, "", "x\r\nInjected: value", "x y", "x\x00y", "tökén", "x" * 4097):
            self.account.get_password.return_value = token
            self.assert_blocked("account_configuration_invalid")
        self.account.get_password.side_effect = RuntimeError("secret failed decryption")
        self.assert_blocked("account_configuration_invalid")

    def test_account_storage_error_is_static_before_http(self):
        self.lookup.side_effect = RuntimeError("sensitive database detail")
        self.assert_blocked("account_configuration_invalid")

    def test_media_ids_links_reactions_and_frozen_templates_do_not_resolve_live_sources(self):
        contents = [
            ("image", {"id": "provider-media", "caption": "Frozen caption"}),
            ("audio", {"link": "https://media.example.test/a.mp3"}),
            ("video", {"id": "video-1"}),
            ("document", {"id": "document-1", "filename": "receipt.pdf"}),
            ("reaction", {"message_id": "wamid.target", "emoji": ""}),
            ("template", {"name": "frozen_template", "language": {"code": "es_MX"},
                "components": [{"type": "body", "parameters": [{"type": "text", "text": "Frozen parameter"}]}]}),
        ]
        for kind, content in contents:
            with self.subTest(kind=kind):
                self.payload = {"messaging_product": "whatsapp", "to": self.intent.peer_id, "type": kind, kind: content}
                self.post.return_value = self.success()
                self.assertEqual(self.send()["state"], "Accepted")
                self.assertEqual(json.loads(self.post.call_args.kwargs["data"]), self.payload)
        self.assertEqual(self.post.call_count, len(contents))
        self.assertTrue(all(call.args[0].get("doctype") == "WhatsApp Account" for call in self.load.call_args_list))

    def test_media_ambiguous_reference_credentials_and_local_file_are_blocked(self):
        for media in ({"id": "x", "link": "https://example.test/a"}, {"link": "file:///tmp/a"},
                      {"link": "https://user:secret@example.test/a"}, {"link": "https://example.test:8443/a"}, {}):
            self.payload = {"messaging_product": "whatsapp", "to": self.intent.peer_id, "type": "image", "image": media}
            self.assert_blocked()

    def test_interactive_button_list_and_flow_are_already_complete(self):
        actions = [
            ("button", {"buttons": [{"type": "reply", "reply": {"id": "choice", "title": "Yes"}}]}),
            ("list", {"button": "Choose", "sections": [{"rows": [{"id": "one", "title": "One"}]}]}),
            ("flow", {"name": "flow", "parameters": {"flow_message_version": "3", "flow_id": "123456", "flow_cta": "Open",
                "flow_action": "navigate", "flow_action_payload": {"screen": "FIRST"}, "flow_token": "already-frozen-token"}}),
        ]
        for kind, action in actions:
            self.payload = {"messaging_product": "whatsapp", "to": self.intent.peer_id, "type": "interactive",
                "interactive": {"type": kind, "body": {"text": "Choose"}, "action": action}}
            self.post.return_value = self.success()
            self.assertEqual(self.send()["state"], "Accepted")
            self.assertEqual(json.loads(self.post.call_args.kwargs["data"]), self.payload)

    def catalog_payload(self, kind="catalog_message"):
        actions = {
            "catalog_message": {"name": "catalog_message"},
            "product": {"catalog_id": "123456", "product_retailer_id": "SKU uno"},
            "product_list": {"catalog_id": "123456", "sections": [
                {"product_items": [{"product_retailer_id": "SKU uno"}]}]},
        }
        interactive = {"type": kind, "body": {"text": "Catálogo disponible"}, "action": actions[kind]}
        if kind == "product_list":
            interactive["header"] = {"type": "text", "text": "Productos"}
        return {"messaging_product": "whatsapp", "to": self.intent.peer_id,
                "type": "interactive", "interactive": interactive}

    def validate_catalog(self, payload):
        return gateway.validate_payload(payload, account_id=self.intent.account_id, peer_id=self.intent.peer_id)

    def assert_catalog_invalid(self, payload):
        with self.assertRaisesRegex(ValueError, "^frozen_payload_invalid$"):
            self.validate_catalog(payload)
        self.lookup.assert_not_called()
        self.load.assert_not_called()
        self.post.assert_not_called()
        self.authority.assert_not_called()

    def test_catalog_messages_validate_canonical_bytes_without_resolving_or_mutating(self):
        for kind in ("catalog_message", "product", "product_list"):
            payload = self.catalog_payload(kind)
            original = copy.deepcopy(payload)
            self.assertEqual(json.loads(self.validate_catalog(payload)), original)
            self.assertEqual(payload, original)
        self.lookup.assert_not_called()
        self.load.assert_not_called()
        self.post.assert_not_called()
        self.authority.assert_not_called()

    def test_catalog_thumbnail_is_optional_but_empty_or_ambiguous_parameters_are_rejected(self):
        payload = self.catalog_payload()
        self.validate_catalog(payload)
        payload["interactive"]["action"]["parameters"] = {"thumbnail_product_retailer_id": "SKU con espacio"}
        self.validate_catalog(payload)
        for parameters in ({}, None, [], {"thumbnail_product_retailer_id": ""},
                           {"thumbnail_product_retailer_id": "   "},
                           {"thumbnail_product_retailer_id": "SKU", "catalog_id": "123456"}):
            with self.subTest(parameters=parameters):
                payload["interactive"]["action"]["parameters"] = parameters
                self.assert_catalog_invalid(payload)

    def test_single_product_body_and_footer_are_optional_and_headers_are_forbidden(self):
        payload = self.catalog_payload("product")
        del payload["interactive"]["body"]
        self.validate_catalog(payload)
        payload["interactive"]["footer"] = {"text": "Consulta disponibilidad"}
        self.validate_catalog(payload)
        for kind in ("product", "catalog_message"):
            payload = self.catalog_payload(kind)
            for header in ({"type": "text", "text": "Forbidden"}, {"type": "image", "image": {"id": "x"}}, None):
                payload["interactive"]["header"] = header
                self.assert_catalog_invalid(payload)

    def test_product_list_requires_a_text_header_and_nonempty_body(self):
        for header in (None, {}, {"type": "image", "image": {"id": "x"}},
                       {"type": "text"}, {"type": "text", "text": ""},
                       {"type": "text", "text": "x" * 61}):
            payload = self.catalog_payload("product_list")
            if header is None:
                del payload["interactive"]["header"]
            else:
                payload["interactive"]["header"] = header
            self.assert_catalog_invalid(payload)
        for kind in ("catalog_message", "product_list"):
            payload = self.catalog_payload(kind)
            del payload["interactive"]["body"]
            self.assert_catalog_invalid(payload)

    def test_product_list_allows_ten_sections_and_thirty_distinct_products_total(self):
        payload = self.catalog_payload("product_list")
        sections = [{"title": f"Section {i}", "product_items": [
            {"product_retailer_id": f"SKU-{i}-{j}"} for j in range(3)]} for i in range(10)]
        payload["interactive"]["action"]["sections"] = sections
        self.assertEqual(json.loads(self.validate_catalog(payload)), payload)
        sections[-1]["product_items"].append({"product_retailer_id": "thirty-first"})
        self.assert_catalog_invalid(payload)
        sections[-1]["product_items"].pop()
        sections.append({"title": "Eleventh", "product_items": [{"product_retailer_id": "one-more"}]})
        self.assert_catalog_invalid(payload)

    def test_product_list_titles_are_optional_for_one_section_and_required_for_multiple(self):
        payload = self.catalog_payload("product_list")
        self.validate_catalog(payload)
        sections = payload["interactive"]["action"]["sections"]
        sections.append({"title": "Second", "product_items": [{"product_retailer_id": "second"}]})
        self.assert_catalog_invalid(payload)
        sections[0]["title"] = "T" * 24
        self.validate_catalog(payload)
        for title in ("", "   ", "T" * 25, None, []):
            sections[0]["title"] = title
            self.assert_catalog_invalid(payload)

    def test_product_list_rejects_duplicate_skus_within_and_across_sections(self):
        payload = self.catalog_payload("product_list")
        sections = payload["interactive"]["action"]["sections"]
        sections[0]["product_items"].append({"product_retailer_id": "SKU uno"})
        self.assert_catalog_invalid(payload)
        sections[0]["product_items"].pop()
        sections[0]["title"] = "One"
        sections.append({"title": "Two", "product_items": [{"product_retailer_id": "SKU uno"}]})
        self.assert_catalog_invalid(payload)

    def test_product_ids_remain_exact_and_blank_control_or_overlong_ids_are_rejected(self):
        for sku in ("SKU con espacio", "áéñ-零", "x" * 140):
            payload = self.catalog_payload("product")
            payload["interactive"]["action"]["product_retailer_id"] = sku
            self.assertEqual(json.loads(self.validate_catalog(payload))["interactive"]["action"]["product_retailer_id"], sku)
        for sku in ("", " ", " SKU", "SKU ", "SKU\tuno", "SKU\nuno", "SKU\x7f", "x" * 141, None, 123, True, []):
            for kind in ("product", "product_list", "catalog_message"):
                payload = self.catalog_payload(kind)
                action = payload["interactive"]["action"]
                if kind == "product":
                    action["product_retailer_id"] = sku
                elif kind == "product_list":
                    action["sections"][0]["product_items"][0]["product_retailer_id"] = sku
                else:
                    action["parameters"] = {"thumbnail_product_retailer_id": sku}
                self.assert_catalog_invalid(payload)
        for catalog in ("", " ", "123 ", "abc", 123, True, [], "1" * 41):
            payload = self.catalog_payload("product")
            payload["interactive"]["action"]["catalog_id"] = catalog
            self.assert_catalog_invalid(payload)

    def test_catalog_subobjects_reject_unknown_keys_without_frozen_payload_rewriting(self):
        for kind in ("catalog_message", "product", "product_list"):
            for path in ((), ("action",), ("body",)):
                payload = self.catalog_payload(kind)
                node = payload["interactive"]
                for key in path:
                    node = node[key]
                node["unrecognized"] = "never sent"
                original = copy.deepcopy(payload)
                self.assert_catalog_invalid(payload)
                self.assertEqual(payload, original)
        for path in (("header",), ("action", "sections", 0),
                     ("action", "sections", 0, "product_items", 0)):
            payload = self.catalog_payload("product_list")
            node = payload["interactive"]
            for key in path:
                node = node[key]
            node["unrecognized"] = "never sent"
            self.assert_catalog_invalid(payload)
        payload = self.catalog_payload()
        payload["interactive"]["action"]["name"] = "other_action"
        self.assert_catalog_invalid(payload)

    def test_catalog_text_bounds_and_malformed_sections_fail_before_provider_lookup(self):
        for kind in ("catalog_message", "product", "product_list"):
            payload = self.catalog_payload(kind)
            payload["interactive"]["body"]["text"] = "B" * 1024
            payload["interactive"]["footer"] = {"text": "F" * 60}
            self.validate_catalog(payload)
            payload["interactive"]["body"]["text"] += "!"
            self.assert_catalog_invalid(payload)
            payload["interactive"]["body"]["text"] = "Valid"
            payload["interactive"]["footer"]["text"] += "!"
            self.assert_catalog_invalid(payload)
        for sections in (None, {}, [], [None], [{}], [{"product_items": []}],
                         [{"product_items": {}}], [{"product_items": [None]}],
                         [{"product_items": [{}]}]):
            payload = self.catalog_payload("product_list")
            payload["interactive"]["action"]["sections"] = sections
            self.assert_catalog_invalid(payload)

    def test_catalog_payloads_use_existing_frozen_submission_path_with_fake_provider_only(self):
        for kind in ("catalog_message", "product", "product_list"):
            self.payload = self.catalog_payload(kind)
            self.post.return_value = self.success()
            self.assertEqual(self.send()["state"], "Accepted")
            self.assertEqual(json.loads(self.post.call_args.kwargs["data"]), self.payload)
            self.assertIs(self.post.call_args.args[0], self.account)
        self.assertEqual(self.post.call_count, 3)

    def test_definitive_graph_rejection_is_failed_and_safe(self):
        for status in (400, 401, 403, 404, 409, 429):
            self.post.return_value = Response(status, {"error": {"code": 190, "message": "secret token and customer body", "error_data": {"secret": "value"}}})
            result = self.send()
            self.assertEqual(result, {"state": "Failed", "reason_code": "provider_rate_limited" if status == 429 else "provider_rejected", "retryable": status == 429})
            self.assertNotIn("secret", json.dumps(result))
            self.assertTrue(self.post.return_value.closed)

    def test_server_error_and_redirect_are_unknown_without_read_or_retry(self):
        for status in (301, 307, 500, 503):
            self.post.return_value = Response(status, chunks=[AssertionError("Must not read redirect/server body")])
            before = self.post.call_count
            result = self.send()
            self.assertEqual(result["state"], "Unknown")
            self.assertIs(result["retryable"], False)
            self.assertEqual(self.post.call_count, before + 1)
            self.assertEqual(self.post.return_value.consumed, 0)
            self.assertTrue(self.post.return_value.closed)

    def test_timeout_connection_and_stream_failure_are_unknown(self):
        for failure in (TimeoutError("secret URL"), ConnectionError("request body"), RuntimeError("unexpected transport error")):
            self.post.side_effect = failure
            self.assertEqual(self.send(), {"state": "Unknown", "reason_code": "provider_response_uncertain", "retryable": False})
        self.post.side_effect = None
        self.post.return_value = Response(chunks=[b'{"messages":', TimeoutError("secret")])
        self.assertEqual(self.send()["state"], "Unknown")
        self.assertTrue(self.post.return_value.closed)

    def test_malformed_success_unproven_rejection_and_wrong_peer_are_unknown(self):
        for response in (Response(payload={}), Response(204, chunks=[]), Response(400, {"error": "wrong"}),
                         Response(400, {"error": {"code": True}}), Response(429, {"error": {"message": "no code"}}),
                         self.success(peer="5215550009999"), self.success(message_id=""),
                         self.success(message_id="wamid.demo-synthetic"), self.success(message_id="wamid.bad\nid"),
                         Response(chunks=[b"not-json"]), Response(payload={}, headers={"Content-Type": "text/html"})):
            self.post.return_value = response
            self.assertEqual(self.send()["state"], "Unknown")
            self.assertTrue(response.closed)

    def test_echoed_input_accepts_metas_canonical_id_but_nothing_else(self):
        sent = self.intent.peer_id
        canonical = sent[:2] + "1" + sent[2:]  # Meta's id for the same mobile (e.g. 52… sent, 521… returned)
        cases = {
            "echoed input, canonical id": ({"input": sent, "wa_id": canonical}, "Accepted"),
            "no echo, id differs": ({"wa_id": canonical}, "Unknown"),
            "echo of another number": ({"input": canonical, "wa_id": canonical}, "Unknown"),
            "echoed input, id not a number": ({"input": sent, "wa_id": "other"}, "Unknown"),
            "echoed input, id missing": ({"input": sent}, "Unknown"),
        }
        for label, (contact, state) in cases.items():
            with self.subTest(label):
                self.post.return_value = Response(payload={"messaging_product": "whatsapp", "contacts": [contact],
                                                           "messages": [{"id": "wamid.canonical-fixture"}]})
                self.assertEqual(self.send()["state"], state)

    def test_response_cap_prevents_buffering_and_closes_stream(self):
        responses = [Response(headers={"Content-Type": "application/json", "Content-Length": str(gateway.MAX_RESPONSE_BYTES + 1)}, chunks=[b"unused"]),
                     Response(chunks=[b"x" * 8192] * 9 + [AssertionError("past cap")])]
        for response in responses:
            self.post.return_value = response
            self.assertEqual(self.send()["state"], "Unknown")
            self.assertTrue(response.closed)
        self.assertEqual(responses[0].consumed, 0)
        self.assertEqual(responses[1].consumed, 9)

    def test_slow_drip_deadline_is_unknown_and_stops_consuming(self):
        response = Response(chunks=[b"{", b"unused"])
        self.post.return_value = response
        with patch.object(gateway.time, "monotonic", side_effect=[0, 1, 31]):
            self.assertEqual(self.send()["state"], "Unknown")
        self.assertEqual(response.consumed, 1)
        self.assertTrue(response.closed)

    def test_duplicate_json_keys_cannot_hide_ambiguous_acceptance(self):
        self.post.return_value = Response(chunks=[b'{"error":{"code":190},"error":null,"messages":[{"id":"wamid.one"}]}'])
        self.assertEqual(self.send()["state"], "Unknown")
        self.assertTrue(self.post.return_value.closed)

    def test_synthetic_and_multiple_recipient_acceptance_are_not_live_success(self):
        for message_id in ("wamid.demo-abc", "not-a-provider-id", "wamid."):
            self.post.return_value = self.success(message_id=message_id)
            self.assertEqual(self.send()["state"], "Unknown")
        self.post.return_value = Response(payload={"messaging_product": "whatsapp", "contacts": [
            {"wa_id": self.intent.peer_id}, {"wa_id": self.intent.peer_id}], "messages": [{"id": "wamid.one"}]})
        self.assertEqual(self.send()["state"], "Unknown")

    def test_closed_response_error_does_not_erase_known_acceptance(self):
        self.post.return_value.close = Mock(side_effect=RuntimeError("close failed"))
        self.assertEqual(self.send(), {"state": "Accepted", "provider_message_id": "wamid.real-fixture"})




class TestReceiptEgress(unittest.TestCase):
	def test_receipt_and_replay_cannot_submit_or_mutate(self):
		from frappe_whatsapp.webhook_receipts import ReceiptError
		for flag in ("meta_webhook_receipt", "meta_webhook_replay"):
			with patch.object(frappe, "flags", frappe._dict({flag: True})), \
				patch.object(transport, "is_demo") as resolve:
				for entry in (transport.api, transport.raw):
					for method in ("POST", "DELETE", "PATCH", "PUT"):
						with self.assertRaises(ReceiptError) as failure:
							entry(None, method, _GRAPH)
						self.assertEqual(failure.exception.reason, "outbound_intent_required")
				resolve.assert_not_called()

	def test_receipt_may_fetch_media(self):
		with patch.object(frappe, "flags", frappe._dict(meta_webhook_receipt="fictional")), \
			patch.object(transport, "is_demo", return_value=False), \
			patch.object(transport, "resolve_account", return_value=None), \
			patch.object(transport.requests, "request", return_value="media") as request:
			self.assertEqual(transport.raw(None, "GET", _GRAPH), "media")
			request.assert_called_once()




class TestEgressInvariant(unittest.TestCase):
	"""Nothing outside transport.py may talk to Meta directly."""

	#: whatsapp_templates._prepare_remote_file downloads an arbitrary,
	#: caller-supplied file URL to attach to a template. It is not an account
	#: scoped Meta Graph call and must NOT be routed through transport.
	#: Path is relative to the directory holding transport.py, which is the app
	#: root — so it carries the inner-package prefix.
	_ALLOWED = {
		("frappe_whatsapp/doctype/whatsapp_templates/whatsapp_templates.py", "requests.get(file_url"),
	}

	def test_no_direct_meta_egress_outside_transport(self):
		# transport.py sits at the app root; rglob from there covers every
		# module in the app, including utils/ which is a SIBLING of the inner
		# package (an earlier hand audit walked only the package and missed the
		# two Meta media-download calls in utils/webhook.py).
		root = pathlib.Path(transport.__file__).parent
		# Widened after review: the first version matched only
		# make_post_request/make_request and requests.(post|get|delete|put),
		# so requests.request(, requests.patch/head, requests.Session(),
		# make_get_request, urllib and httpx would all have slipped past and
		# the test would have stayed green while Demo mode was bypassed.
		pattern = re.compile(
			r"\b(make_post_request|make_request|make_get_request|make_put_request)\s*\("
			r"|\brequests\.[A-Za-z_]+\s*\("
			r"|\bhttpx\.[A-Za-z_]+\s*\("
			r"|\burllib\.request\.[A-Za-z_]+\s*\("
		)
		offenders = []
		for py in root.rglob("*.py"):
			rel = py.relative_to(root).as_posix()
			if rel == "transport.py" or "/test_" in f"/{rel}" or rel.startswith("tests/"):
				continue
			for i, line in enumerate(py.read_text().splitlines(), 1):
				if not pattern.search(line):
					continue
				if any(rel == a and frag in line for a, frag in self._ALLOWED):
					continue
				offenders.append(f"{rel}:{i}: {line.strip()}")
		self.assertEqual(
			offenders, [],
			"Direct Meta egress found outside transport.py — route it through "
			"transport.api()/transport.raw() so Demo mode cannot be bypassed:\n"
			+ "\n".join(offenders),
		)




class TestPeerCandidates(unittest.TestCase):
	def test_mexican_legacy_mobile_pair_both_ways(self):
		self.assertEqual(window.peer_candidates("526691234567"), ["526691234567", "5216691234567"])
		self.assertEqual(window.peer_candidates("+52 1 669 123 4567"), ["526691234567", "5216691234567"])

	def test_other_numbers_are_exact_never_a_ten_digit_suffix(self):
		self.assertEqual(window.peer_candidates("+1 555 019 4001"), ["15550194001"])
		self.assertEqual(window.peer_candidates("447700900123"), ["447700900123"])

	def test_a_user_id_is_its_own_only_spelling(self):
		# «US.» and ten digits: reading its digits would name a phone.
		self.assertEqual(window.peer_candidates("US.6505551234"), ["US.6505551234"])

	def test_not_a_number(self):
		for value in (None, "", "abc", "1234567", "1" * 16):
			with self.subTest(value=value):
				self.assertEqual(window.peer_candidates(value), [])




class TestEvidence(unittest.TestCase):
	def setUp(self):
		self.enterContext(patch.object(frappe.db, "exists", return_value=True))
		self.enterContext(patch.object(window.identity, "business_of", return_value="WABA"))
		self.user_ids = self.enterContext(patch.object(window.identity, "user_ids_of", return_value=[]))
		self.sql = self.enterContext(patch.object(frappe.db, "sql"))

	def test_bounds_exclude_future_and_exactly_24h_old_evidence(self):
		self.sql.return_value = [frappe._dict(name="R1", ts=NOW - 60)]
		found = window.evidence("PID", "APP", "526691234567", now=NOW)
		self.assertEqual(found, {"receipt": "R1", "timestamp": NOW - 60})
		query, params = self.sql.call_args.args
		self.assertIn("state='Processed'", query)
		self.assertIn(">%s", query)
		self.assertIn("<=%s", query)
		self.assertEqual(params, ("PID", "APP", "526691234567", NOW - window.WINDOW_SECONDS, NOW))
		self.assertNotIn("FOR UPDATE", query)

	def test_locked_read_revalidates_one_primary_key_row(self):
		self.sql.side_effect = [[frappe._dict(name="R1", ts=NOW - 60)], [("R1",)]]
		self.assertTrue(window.evidence("PID", "APP", "526691234567", now=NOW, lock=True))
		locked_query, locked_params = self.sql.call_args.args
		self.assertIn("name=%s", locked_query)
		self.assertIn("FOR UPDATE", locked_query)
		self.assertEqual(locked_params[0], "R1")

	def test_lost_revalidation_is_no_evidence(self):
		self.sql.side_effect = [[frappe._dict(name="R1", ts=NOW - 60)], []]
		self.assertIsNone(window.evidence("PID", "APP", "526691234567", now=NOW, lock=True))

	def test_a_customer_who_now_hides_their_number_still_wrote_to_us(self):
		self.user_ids.return_value = ["MX.77"]
		self.sql.return_value = [frappe._dict(name="R1", ts=NOW - 60)]
		self.assertTrue(window.evidence("PID", "APP", "5216691234567", now=NOW))
		query, params = self.sql.call_args.args
		self.assertIn("from_user_id", query)
		self.assertEqual(params[2:4], ("5216691234567", "MX.77"))
		self.assertEqual(query.count("%s"), len(params))

	def test_a_user_id_is_matched_whole_and_never_as_a_number(self):
		self.sql.return_value = [frappe._dict(name="R1", ts=NOW - 60)]
		self.assertTrue(window.evidence("PID", "APP", "US.13491208655302741918", now=NOW))
		query, params = self.sql.call_args.args
		self.assertNotIn("messages[0].from'", query)
		self.assertEqual(params[2], "US.13491208655302741918")
		self.assertEqual(query.count("%s"), len(params))

	def test_missing_identity_never_queries(self):
		for args in (("", "APP", "52669"), ("PID", None, "52669"), ("PID", "APP", "+52669"), ("PID", "APP", None)):
			with self.subTest(args=args):
				self.assertIsNone(window.evidence(*args, now=NOW))
		self.sql.assert_not_called()




class TestIsOpen(unittest.TestCase):
	A = frappe._dict(name="A", phone_id="PID-A", app_id="APP", status="Active")
	B = frappe._dict(name="B", phone_id="PID-B", app_id="APP", status="Active")

	def test_open_on_one_account_closed_on_another_for_the_same_customer(self):
		def evidence(phone_id, app_id, peer, now=None):
			if phone_id == "PID-A" and peer == "5216691234567":
				return frappe._dict(receipt="R1", timestamp=NOW - 100)
			return None

		with patch.object(window, "evidence", side_effect=evidence):
			a = window.is_open(self.A, "526691234567", now=NOW)
			b = window.is_open(self.B, "526691234567", now=NOW)
		self.assertTrue(a.open)
		self.assertEqual(a.peer, "5216691234567")
		self.assertEqual(a.closes_at, NOW - 100 + window.WINDOW_SECONDS)
		self.assertFalse(b.open)
		self.assertEqual(b.reason, "closed")
		self.assertEqual(b.peer, "526691234567")

	def test_latest_spelling_wins(self):
		stamps = {"526691234567": NOW - 500, "5216691234567": NOW - 50}
		with patch.object(window, "evidence", side_effect=lambda p, a, peer, now=None: frappe._dict(receipt=peer, timestamp=stamps[peer])):
			self.assertEqual(window.is_open(self.A, "526691234567", now=NOW).peer, "5216691234567")

	def test_inactive_or_incomplete_account_and_bad_number(self):
		with patch.object(window, "evidence") as evidence:
			self.assertEqual(window.is_open(frappe._dict(self.A, status="Inactive"), "526691234567").reason, "account_unavailable")
			self.assertEqual(window.is_open(frappe._dict(self.A, app_id=""), "526691234567").reason, "account_unavailable")
			self.assertEqual(window.is_open(self.A, "12").reason, "invalid_number")
		evidence.assert_not_called()




class TestSessionDocument(unittest.TestCase):
	def setUp(self):
		self.account = frappe._dict(name="acct", url="https://graph.facebook.com", version="v23.0", phone_id="991122")
		self.account.get_password = Mock(return_value="fake-token")
		self.enterContext(patch.object(frappe, "get_doc", return_value=self.account))
		self.enterContext(patch.object(frappe.utils, "get_url", return_value="https://shop.example.test"))
		self.enterContext(patch.object(frappe, "get_installed_apps", return_value=[]))
		self.files = self.enterContext(patch.object(frappe.db, "get_value", return_value=None))
		self.api = self.enterContext(patch.object(transport, "api", return_value={"messages": [{"id": "wamid.doc"}]}))
		self.enterContext(patch("frappe_whatsapp.coexistence.assert_sendable"))
		self.enterContext(patch.object(frappe, "get_hooks", return_value=[]))

	def message(self, **extra):
		doc = WhatsAppMessage.__new__(WhatsAppMessage)
		doc.__dict__.update(dict(
			doctype="WhatsApp Message", type="Outgoing", to="526691234567", template=None,
			whatsapp_account="acct", content_type="document", message_type="Manual", message_id=None,
			message="Comprobante", attach="/private/files/a1b2c3.pdf", attach_filename=None,
			is_reply=False, reply_to_message_id=None, flags=frappe._dict(), status=None,
		))
		doc.__dict__.update(extra)
		return doc

	def test_private_upload_failure_refuses_without_a_link_send(self):
		doc = self.message()
		with patch.object(WhatsAppMessage, "_upload_local_media", return_value=(None, "document")):
			with self.assertRaisesRegex(frappe.ValidationError, "archivo privado"):
				doc.send_outgoing()
		self.api.assert_not_called()

	def test_uploaded_document_keeps_its_display_filename(self):
		doc = self.message(attach_filename="ACC-SINV-0001.pdf")
		with patch.object(WhatsAppMessage, "_upload_local_media", return_value=("media-1", "document")):
			doc.send_outgoing()
		sent = json.loads(self.api.call_args.kwargs["data"])
		self.assertEqual(sent["document"], {"id": "media-1", "caption": "Comprobante", "filename": "ACC-SINV-0001.pdf"})

	def test_file_row_name_then_url_basename(self):
		self.files.return_value = "Ticket 0001.pdf"
		with patch.object(WhatsAppMessage, "_upload_local_media", return_value=("media-1", "document")):
			self.message().send_outgoing()
		self.assertEqual(json.loads(self.api.call_args.kwargs["data"])["document"]["filename"], "Ticket 0001.pdf")
		self.files.return_value = None
		with patch.object(WhatsAppMessage, "_upload_local_media", return_value=("media-1", "document")):
			self.message(attach="/files/Mi%20ticket.pdf").send_outgoing()
		self.assertEqual(json.loads(self.api.call_args.kwargs["data"])["document"]["filename"], "Mi ticket.pdf")

	def test_public_file_keeps_its_legacy_link_fallback(self):
		with patch.object(WhatsAppMessage, "_upload_local_media", return_value=(None, "document")):
			self.message(attach="/files/catalogo.pdf").send_outgoing()
		sent = json.loads(self.api.call_args.kwargs["data"])
		self.assertEqual(sent["document"]["link"], "https://shop.example.test/files/catalogo.pdf")


	def test_durable_only_send_refuses_before_upload_without_a_native_route(self):
		doc = self.message(flags=frappe._dict(require_native=True))
		with patch.object(WhatsAppMessage, "_upload_local_media") as upload:
			with self.assertRaisesRegex(frappe.ValidationError, "ya no está conectada"):
				doc.send_outgoing()
		upload.assert_not_called()
		self.api.assert_not_called()

	def test_durable_only_send_never_posts_when_governance_vanished_after_upload(self):
		import sys
		import types

		bridge = types.SimpleNamespace(governing_conversation=Mock(side_effect=["conv-1", None]))
		crm_modules = {"crm": types.ModuleType("crm"), "crm.api": types.ModuleType("crm.api"), "crm.api.outbox_bridge": bridge}
		doc = self.message(flags=frappe._dict(require_native=True), attach_filename="T.pdf")
		with patch.dict(sys.modules, crm_modules), \
			patch.object(frappe, "get_installed_apps", return_value=["crm"]), \
			patch.object(WhatsAppMessage, "_upload_local_media", return_value=("media-1", "document")):
			with self.assertRaises(frappe.ValidationError):
				doc.send_outgoing()
		self.api.assert_not_called()




class TestOutgoingDefault(unittest.TestCase):
	def test_settings_choice_wins_even_when_inactive(self):
		with patch.object(frappe.db, "get_single_value", return_value="Dueño"), \
			patch.object(frappe.db, "exists", return_value=True), \
			patch.object(frappe, "get_all") as flags:
			self.assertEqual(utils.outgoing_default(), "Dueño")
		flags.assert_not_called()

	def test_empty_settings_adopt_only_one_unambiguous_active_flag(self):
		with patch.object(frappe.db, "get_single_value", return_value=None):
			with patch.object(frappe, "get_all", return_value=["Tienda"]) as flags:
				self.assertEqual(utils.outgoing_default(), "Tienda")
			self.assertEqual(flags.call_args.kwargs["filters"], {"is_default_outgoing": 1, "status": "Active"})
			with patch.object(frappe, "get_all", return_value=["Tienda", "Dueño"]):
				self.assertIsNone(utils.outgoing_default())
			with patch.object(frappe, "get_all", return_value=[]):
				self.assertIsNone(utils.outgoing_default())

	def test_deleted_settings_choice_is_not_trusted(self):
		with patch.object(frappe.db, "get_single_value", return_value="Gone"), \
			patch.object(frappe.db, "exists", return_value=False), \
			patch.object(frappe, "get_all", return_value=[]):
			self.assertIsNone(utils.outgoing_default())




class TestLegacySendTemplateGuards(unittest.TestCase):
	def setUp(self):
		self.reference = Mock(doctype="Sales Invoice")
		self.reference.name = "SINV-1"
		self.enterContext(patch.object(frappe.utils, "get_url", return_value="https://shop.example.test"))

	def test_private_file_of_another_document_is_refused_before_save(self):
		outgoing = Mock()
		with patch.object(frappe, "get_doc", side_effect=[self.reference, outgoing]), \
			patch.object(frappe, "get_all", return_value=[]) as files, \
			patch.object(frappe, "get_hooks", return_value=[]):
			with self.assertRaises(frappe.PermissionError):
				send_template("526691234567", "Sales Invoice", "SINV-1", "tpl", attach="/private/files/other.pdf")
		self.assertEqual(files.call_args.kwargs["filters"]["attached_to_name"], "SINV-1")
		outgoing.save.assert_not_called()

	def test_accepted_send_reports_its_real_status(self):
		outgoing = Mock(status="Queued")
		outgoing.name = "WA-1"
		with patch.object(frappe, "get_doc", side_effect=[self.reference, outgoing]), \
			patch.object(frappe, "get_hooks", return_value=[]):
			self.assertEqual(send_template("526691234567", "Sales Invoice", "SINV-1", "tpl"), {"name": "WA-1", "status": "Queued"})




class TestControllerBoundary(unittest.TestCase):
	"""Every outgoing send (API insert, CRM composer, retry) passes the business guard and the site-file check before anything is uploaded or queued."""

	def setUp(self):
		self.account = frappe._dict(name="acct", url="https://graph.facebook.com", version="v23.0", phone_id="991122")
		self.account.get_password = Mock(return_value="fake-token")
		self.enterContext(patch.object(frappe, "get_doc", return_value=self.account))
		self.enterContext(patch.object(frappe.utils, "get_url", return_value="https://shop.example.test"))
		self.enterContext(patch.object(frappe, "get_installed_apps", return_value=[]))
		self.api = self.enterContext(patch.object(transport, "api", return_value={"messages": [{"id": "wamid.x"}]}))
		self.raw = self.enterContext(patch.object(transport, "raw"))
		self.enterContext(patch("frappe_whatsapp.coexistence.assert_sendable"))

	def message(self, **extra):
		return TestSessionDocument.message(self, **extra)

	def test_business_guard_sees_the_message_before_any_upload(self):
		guard = Mock(side_effect=frappe.PermissionError("Solo el dueño"))
		with patch.object(frappe, "get_hooks", return_value=["app.guard"]), \
			patch.object(frappe, "get_attr", return_value=guard), \
			patch.object(WhatsAppMessage, "_upload_local_media") as upload:
			doc = self.message()
			with self.assertRaises(frappe.PermissionError):
				doc.send_outgoing()
		self.assertIs(guard.call_args.kwargs["message"], doc)
		self.assertEqual(guard.call_args.kwargs["whatsapp_account"], "acct")
		upload.assert_not_called()
		self.api.assert_not_called()

	def _site(self, rows, readable=True):
		from pathlib import Path

		self.enterContext(patch.object(frappe, "get_hooks", return_value=[]))
		self.enterContext(patch.object(frappe, "get_site_path", side_effect=lambda *parts: str(Path("/fictional/site").joinpath(*parts))))
		self.enterContext(patch.object(Path, "is_file", return_value=True))
		self.enterContext(patch.object(frappe.db, "get_value", side_effect=lambda dt, filters, *a, **k: rows.get(filters.get("file_url")) if isinstance(filters, dict) else None))
		self.perm = self.enterContext(patch.object(frappe, "has_permission", return_value=readable))

	def test_private_file_without_its_file_row_never_reaches_meta(self):
		self._site({})
		with self.assertRaises(frappe.PermissionError):
			self.message(attach="/private/files/other-customer.pdf").send_outgoing()
		self.raw.assert_not_called()
		self.api.assert_not_called()

	def test_private_file_the_sender_cannot_read_never_reaches_meta(self):
		self._site({"/private/files/inv.pdf": "FILE-1"}, readable=False)
		with self.assertRaises(frappe.PermissionError):
			self.message(attach="/private/files/inv.pdf").send_outgoing()
		self.assertEqual(self.perm.call_args.kwargs.get("doc"), "FILE-1")
		self.raw.assert_not_called()

	def test_traversal_out_of_the_files_directory_is_refused(self):
		self._site({"/private/files/../../site_config.json": "FILE-X"})
		with self.assertRaises(frappe.ValidationError):
			self.message(attach="/private/files/../../site_config.json").send_outgoing()
		self.raw.assert_not_called()


	def test_an_alias_of_a_site_path_is_refused_not_resolved(self):
		# The business guard judges the File of the URL as written; uploading the
		# canonical file behind an alias would send a document it never judged.
		self._site({"/private/files/inv.pdf": "FILE-1", "/files/cat.pdf": "FILE-2"})
		for alias in (
			"/private/files/./inv.pdf",
			"/private/files//inv.pdf",
			"/private/files/x/../inv.pdf",
			"/private/files/%2e/inv.pdf",
			"https://shop.example.test/private/files/./inv.pdf",
			"/files/./cat.pdf",
		):
			# `//` reads as an absolute path and meets the traversal refusal first.
			with self.subTest(alias=alias), self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
				self.message(attach=alias).send_outgoing()
		self.raw.assert_not_called()
		self.api.assert_not_called()



class TestExactWindow(unittest.TestCase):
	A = frappe._dict(name="A", phone_id="PID-A", app_id="APP", status="Active")

	def test_exact_checks_only_the_given_spelling(self):
		def evidence(phone_id, app_id, peer, now=None):
			return frappe._dict(receipt="R", timestamp=NOW - 5) if peer == "5216691234567" else None

		with patch.object(window, "evidence", side_effect=evidence):
			self.assertFalse(window.is_open(self.A, "526691234567", now=NOW, exact=True).open)
			self.assertTrue(window.is_open(self.A, "5216691234567", now=NOW, exact=True).open)
			self.assertTrue(window.is_open(self.A, "526691234567", now=NOW).open)




class NativeRefusal(frappe.ValidationError):
    native_refusal = True  # what crm.api.outbox_bridge.NativeSendRefused declares




class BridgeCase(unittest.TestCase):
    def setUp(self):
        self.bridge = types.ModuleType("crm.api.outbox_bridge")
        self.bridge.governing_conversation = Mock(return_value="CRM-CONVERSATION-1")
        self.bridge.queue_transcript = Mock(return_value="CRM-INTENT-1")
        self.bridge.requeue_transcript = Mock(return_value="CRM-INTENT-1")
        self.enterContext(patch.dict(sys.modules, {"crm.api.outbox_bridge": self.bridge}))
        self.apps = self.enterContext(patch.object(frappe, "get_installed_apps",
                                                   return_value=["frappe", "crm", "frappe_whatsapp"]))
        self.account = frappe._dict(name="Fictional Live", url="https://graph.facebook.com", version="v23.0",
                                    phone_id="111001")
        self.account.get_password = Mock(side_effect=AssertionError("a deferred send never reads the token"))
        self.get_doc = self.enterContext(patch.object(frappe, "get_doc", return_value=self.account))
        self.savepoint = self.enterContext(patch.object(frappe.db, "savepoint"))
        self.release = self.enterContext(patch.object(frappe.db, "release_savepoint"))
        self.rollback = self.enterContext(patch.object(frappe.db, "rollback"))
        self.api = self.enterContext(patch.object(transport, "api", side_effect=AssertionError("no Meta request")))
        self.enterContext(patch.object(coexistence, "assert_sendable"))
        self.enterContext(patch.object(frappe, "get_hooks", return_value=[]))
        self.payload = {"messaging_product": "whatsapp", "to": PEER, "type": "text",
                        "text": {"preview_url": True, "body": "Tu equipo está listo"}}

    def message(self, **values):
        fields = {"doctype": "WhatsApp Message", "type": "Outgoing", "message_type": "Manual", "content_type": "text",
                  "to": "+" + PEER, "message": "Tu equipo está listo", "whatsapp_account": self.account.name,
                  "attach": None, "is_reply": 0, "reply_to_message_id": None, "status": "Failed",
                  "message_id": "wamid.previous", "failure_reason": "previous failure"}
        fields.update(values)
        return WhatsAppMessage(fields)




class TestDeferToNative(BridgeCase):
    def test_new_governed_send_is_a_queued_transcript_and_never_reaches_meta(self):
        doc = self.message()
        doc.send_outgoing()
        self.bridge.governing_conversation.assert_called_once_with(self.account, PEER)
        self.assertEqual((doc.status, doc.message_id, doc.failure_reason, doc.to), ("Queued", None, None, PEER))
        self.assertTrue(doc.flags.native_deferred)
        self.savepoint.assert_called_once()
        point = self.savepoint.call_args.args[0]
        self.assertTrue(point.startswith("native_transcript_"))
        self.assertEqual(doc.flags.native_transcript, (self.account.name, self.payload, point))
        self.bridge.queue_transcript.assert_not_called()  # the row has no name yet
        self.bridge.requeue_transcript.assert_not_called()
        self.api.assert_not_called()
        self.account.get_password.assert_not_called()

    def test_after_insert_freezes_the_intent_and_releases_the_savepoint(self):
        doc = self.message()
        doc.send_outgoing()
        point = self.savepoint.call_args.args[0]
        doc.name = "WA-MSG-0001"
        doc.after_insert()
        self.get_doc.assert_called_with("WhatsApp Account", self.account.name)
        self.bridge.queue_transcript.assert_called_once_with(doc, self.account, self.payload)
        self.release.assert_called_once_with(point)
        self.rollback.assert_not_called()
        self.assertNotIn("native_transcript", doc.flags)
        doc.after_insert()  # a second save of the same row queues nothing more
        self.assertEqual(self.bridge.queue_transcript.call_count, 1)

    def test_after_insert_without_a_deferred_send_does_nothing(self):
        doc = self.message(name="WA-MSG-0002")
        doc.after_insert()
        self.bridge.queue_transcript.assert_not_called()
        self.release.assert_not_called()
        self.rollback.assert_not_called()

    def test_refused_intent_rolls_back_the_insert_and_raises_the_same_error(self):
        refusal = NativeRefusal("La conversación está en pausa. Toma el control para responder.")
        self.bridge.queue_transcript.side_effect = refusal
        doc = self.message()
        doc.send_outgoing()
        point = self.savepoint.call_args.args[0]
        doc.name = "WA-MSG-0003"
        with self.assertRaises(NativeRefusal) as raised:
            doc.after_insert()
        self.assertIs(raised.exception, refusal)
        self.rollback.assert_called_once_with(save_point=point)
        self.release.assert_not_called()

    def test_a_transaction_already_ended_never_masks_the_refusal(self):
        refusal = NativeRefusal("conversation_owned")
        self.bridge.queue_transcript.side_effect = refusal
        self.rollback.side_effect = RuntimeError("savepoint does not exist: deadlock ended the transaction")
        doc = self.message()
        doc.send_outgoing()
        doc.name = "WA-MSG-0004"
        with self.assertRaises(NativeRefusal) as raised:
            doc.after_insert()
        self.assertIs(raised.exception, refusal)

    def test_resend_of_an_existing_row_requeues_its_own_intent(self):
        doc = self.message(name="WA-MSG-0005")
        doc.send_outgoing()
        self.bridge.requeue_transcript.assert_called_once_with(doc)
        self.bridge.queue_transcript.assert_not_called()
        self.savepoint.assert_not_called()
        self.assertEqual(doc.status, "Queued")
        self.assertNotIn("native_transcript", doc.flags)
        self.api.assert_not_called()

    def test_resend_without_an_intent_queues_exactly_one(self):
        self.bridge.requeue_transcript.return_value = None
        doc = self.message(name="WA-MSG-0006")
        doc.send_outgoing()
        self.bridge.requeue_transcript.assert_called_once_with(doc)
        self.bridge.queue_transcript.assert_called_once_with(doc, self.account, self.payload)
        self.savepoint.assert_not_called()

    def test_crm_refusal_reaches_the_caller_unchanged(self):
        refusal = NativeRefusal("El asistente atiende esta conversación. Toma el control para responder.")
        self.bridge.governing_conversation.side_effect = refusal
        doc = self.message(status=None)
        with self.assertRaises(NativeRefusal) as raised:
            doc.send_outgoing()
        self.assertIs(raised.exception, refusal)
        self.assertIsNone(doc.status)  # not a transport failure
        self.api.assert_not_called()




class TestLegacyPathUnchanged(BridgeCase):
    def setUp(self):
        super().setUp()
        self.account.get_password = Mock(return_value="fictional-token")
        self.api.side_effect = None
        self.api.return_value = {"messages": [{"id": "wamid.legacy-fixture"}]}

    def assert_legacy_send(self, doc):
        self.assertEqual((doc.status, doc.message_id), ("Success", "wamid.legacy-fixture"))
        self.assertFalse(doc.flags.get("native_deferred"))
        self.api.assert_called_once()
        self.assertEqual(self.api.call_args.args[:3],
                         (self.account, "POST", "https://graph.facebook.com/v23.0/111001/messages"))
        self.savepoint.assert_not_called()
        self.bridge.queue_transcript.assert_not_called()
        self.bridge.requeue_transcript.assert_not_called()

    def test_ungoverned_recipient_keeps_the_legacy_send(self):
        self.bridge.governing_conversation.return_value = None
        doc = self.message()
        doc.send_outgoing()
        self.bridge.governing_conversation.assert_called_once_with(self.account, PEER)
        self.assert_legacy_send(doc)

    def test_without_crm_installed_the_bridge_is_never_consulted(self):
        self.apps.return_value = ["frappe", "frappe_whatsapp"]
        doc = self.message()
        doc.send_outgoing()
        self.bridge.governing_conversation.assert_not_called()
        self.assert_legacy_send(doc)

    def test_crm_without_the_bridge_module_keeps_the_legacy_send(self):
        with patch.dict(sys.modules, {"crm.api.outbox_bridge": None}):
            doc = self.message()
            doc.send_outgoing()
        self.assert_legacy_send(doc)




class RetriedMessage:
    """What bulk retry touches on a WhatsApp Message row."""

    def __init__(self, name, *, defer=False):
        self.name, self.message_id, self.status = name, "wamid.kept", "Failed"
        self.flags = frappe._dict()
        self.saved = []
        self.defer = defer

    def db_update(self):
        self.saved.append((self.status, self.message_id))

    def send_outgoing(self):
        if self.defer:
            self.status, self.flags.native_deferred = "Queued", True




class TestBulkRetry(BridgeCase):
    def setUp(self):
        super().setUp()
        self.bulk = BulkWhatsAppMessage({"doctype": "Bulk WhatsApp Message", "name": "BULK-0001"})
        self.intents = {"WA-NATIVE"}
        self.exists = self.enterContext(patch.object(frappe.db, "exists", side_effect=self.row_exists))
        self.has_column = self.enterContext(patch.object(frappe.db, "has_column", return_value=True))
        self.log = self.enterContext(patch.object(frappe, "log_error"))

    def row_exists(self, doctype, filters=None):
        if doctype == "DocType":
            return filters == "CRM Outbound Intent"
        if doctype == "CRM Outbound Intent":
            return filters["transcript_message"] in self.intents
        raise AssertionError(f"unexpected exists({doctype!r}, {filters!r})")

    def retry(self, row):
        self.get_doc.return_value = row
        self.bulk.resend_single_message(row.name)
        self.get_doc.assert_called_with("WhatsApp Message", row.name)

    def test_native_row_is_left_to_its_intent_with_provider_id_intact(self):
        row = RetriedMessage("WA-NATIVE")
        self.retry(row)
        self.bridge.requeue_transcript.assert_called_once_with(row)
        self.assertEqual((row.message_id, row.status, row.saved), ("wamid.kept", "Failed", []))
        self.exists.assert_any_call("CRM Outbound Intent", {"transcript_message": "WA-NATIVE"})
        self.log.assert_not_called()

    def test_native_requeue_failure_is_logged_and_skipped_not_sent_again(self):
        self.bridge.requeue_transcript.side_effect = RuntimeError("intent is Accepted")
        row = RetriedMessage("WA-NATIVE")
        self.retry(row)
        self.assertEqual(row.saved, [])
        self.log.assert_called_once_with(title="WhatsApp bulk retry skipped a native send: WA-NATIVE")

    def test_legacy_row_deferred_on_resend_is_queued_not_success(self):
        row = RetriedMessage("WA-LEGACY", defer=True)
        self.retry(row)
        self.bridge.requeue_transcript.assert_not_called()
        self.assertEqual(row.saved, [("Queued", None), ("Queued", None)])

    def test_legacy_row_sent_again_is_success(self):
        row = RetriedMessage("WA-LEGACY")
        self.retry(row)
        self.assertEqual(row.saved, [("Queued", None), ("Success", None)])

    def test_native_detection_needs_crm_and_its_migrated_schema(self):
        self.apps.return_value = ["frappe", "frappe_whatsapp"]
        self.assertFalse(BulkWhatsAppMessage._native_transcript("WA-NATIVE"))
        self.exists.assert_not_called()
        self.apps.return_value = ["frappe", "crm", "frappe_whatsapp"]
        self.has_column.return_value = False  # CRM installed, transcript_message not migrated yet
        self.assertFalse(BulkWhatsAppMessage._native_transcript("WA-NATIVE"))
        self.has_column.assert_called_with("CRM Outbound Intent", "transcript_message")
        self.has_column.return_value = True
        self.assertTrue(BulkWhatsAppMessage._native_transcript("WA-NATIVE"))
        self.assertFalse(BulkWhatsAppMessage._native_transcript("WA-LEGACY"))




def grant(kind="read", message_id=WAMID, account_id=ACCOUNT_ID, provider="WhatsApp"):
    return ("conv-name", provider, account_id, PEER__native_signals, kind, message_id, "nonce")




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
            (grant("read"), {**read, "to": PEER__native_signals}),
            (grant("read"), {**read, "status": "delivered"}),
            (grant("typing"), {**typing, "typing_indicator": {"type": "audio"}}),
            (grant("read"), {"recipient": {"id": PEER__native_signals}, "sender_action": "mark_seen"}),
        ):
            with self.subTest(lent=lent, body=body):
                self.lend(lent)
                with self.assertRaisesRegex(legacy_outbox.LegacySendBlocked, "legacy_action_recipient_unverified"):
                    self.post(body)
        self.http.assert_not_called()




class TestSendSignal(GrantMixin, unittest.TestCase):
    def setUp(self):
        self.conversation = frappe._dict(
            name="conv-name", provider="WhatsApp", account_id=ACCOUNT_ID, peer_id=PEER__native_signals, account_record="fictional-account"
        )
        self.account = frappe._dict(name="fictional-account", phone_id=ACCOUNT_ID, version="v23.0", mode="Live", status="Active")
        self.enterContext(patch.object(native_signals, "_account", return_value=(self.account, "fictional-token")))
        self.rows = self.enterContext(
            patch.object(frappe.db, "get_values", return_value=[frappe._dict({"from": PEER__native_signals, "whatsapp_account": "fictional-account"})])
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
                    {"from": PEER__native_signals, "whatsapp_account": "another-account"}):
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
