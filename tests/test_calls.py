"""Voice calls: the `calls` webhook, the Calling API client and the guard that lets a call out."""

import copy
import datetime
import json
import unittest
from unittest.mock import Mock, patch

import frappe

from frappe_whatsapp import call_events, calling, legacy_outbox, native_outbox, transport, webhook_receipts
from frappe_whatsapp.frappe_whatsapp.tests.fakes import Account, account
from frappe_whatsapp.utils import signature, webhook

OFFER = "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\n"
CALL = "wacid.fictional"
CUSTOMER = "5215550001111"
SHOP = {"display_phone_number": "15555550100", "phone_number_id": "111001"}


def connect(**extra):
    return {"id": CALL, "from": CUSTOMER, "to": "15555550100", "event": "connect", "timestamp": "1790000000",
            "direction": "USER_INITIATED", "session": {"sdp_type": "offer", "sdp": OFFER}, **extra}


def value(**parts):
    return {"messaging_product": "whatsapp", "metadata": SHOP,
            "contacts": [{"profile": {"name": "Cliente"}, "wa_id": CUSTOMER, "user_id": "MX.1"}], **parts}


def scoped(change_value, field="calls"):
    return signature.ScopedChange("waba-a", "app-a", ("Shop",), {"field": field, "value": change_value})


def reply(payload, status=200):
    return Mock(status_code=status, json=Mock(return_value=payload))


class TestCallWebhook(unittest.TestCase):
    def test_every_event_is_its_own_receipt_and_a_repeat_keeps_its_identity(self):
        ended = {"id": CALL, "event": "terminate", "timestamp": "1790000060", "direction": "USER_INITIATED"}
        change = scoped(value(calls=[connect(), ended], statuses=[{"id": "wacid.out", "status": "RINGING"}]))
        events = list(webhook.receipt_events(change))
        self.assertEqual([event["event_type"] for event in events], ["call"] * 3)
        self.assertEqual(len({event["event_id"] for event in events}), 3)
        self.assertEqual([e["event_id"] for e in webhook.receipt_events(copy.deepcopy(change))],
                         [e["event_id"] for e in events])
        for event in events:
            atom = event["payload"]["change"]["value"]
            self.assertEqual(len(atom.get("calls", [])) + len(atom.get("statuses", [])), 1)
            self.assertEqual(atom["metadata"], SHOP)

    def test_an_event_without_identity_is_refused_whole(self):
        for broken in ({"event": "connect"}, {"id": CALL, "event": "surprise"}):
            with self.assertRaises(webhook_receipts.ReceiptError):
                list(webhook.receipt_events(scoped(value(calls=[broken]))))

    def test_a_call_must_name_a_number_of_the_signing_account(self):
        shop = account(phone="111001")
        body = {"object": "whatsapp_business_account", "entry": [
            {"id": "waba-a", "changes": [{"field": "calls", "value": value(calls=[connect()])}]}]}
        self.assertEqual(signature.scope_payload(body, [shop], "app-a")[0].accounts, ("a",))
        for metadata in ({}, {"phone_number_id": "999"}):
            other = copy.deepcopy(body)
            other["entry"][0]["changes"][0]["value"]["metadata"] = metadata
            with self.assertRaises(frappe.PermissionError):
                signature.scope_payload(other, [shop], "app-a")

    def test_a_ringing_call_goes_ahead_of_waiting_messages(self):
        with patch.object(frappe, "enqueue", create=True) as enqueue:
            webhook_receipts.enqueue_receipts(["r-call", "r-message"], {"r-call": "call", "r-message": "message"})
        ahead = {c.kwargs["receipt_name"]: (c.kwargs["queue"], c.kwargs["at_front"]) for c in enqueue.call_args_list}
        self.assertEqual(ahead, {"r-call": ("short", True), "r-message": ("short", False)})


class TestDescribe(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(call_events, "convert_utc_to_system_timezone",
            side_effect=lambda moment: moment.astimezone(datetime.timezone(datetime.timedelta(hours=-7)))))

    def test_an_incoming_call_in_the_sites_words(self):
        event = call_events.describe(value(calls=[connect()]), account="Shop")
        self.assertEqual((event["kind"], event["direction"], event["peer"], event["peer_id"], event["profile_name"]),
                         ("connect", "Incoming", CUSTOMER, "MX.1", "Cliente"))
        self.assertEqual((event["sdp"], event["phone_id"], event["account"]), (OFFER, "111001", "Shop"))
        self.assertEqual(event["at"], datetime.datetime(2026, 9, 21, 7, 13, 20))

    def test_a_call_from_the_shop_names_the_customer_it_went_to(self):
        call = connect(direction="BUSINESS_INITIATED", **{"from": "15555550100", "to": CUSTOMER})
        event = call_events.describe(value(calls=[call]), account="Shop")
        self.assertEqual((event["direction"], event["peer"]), ("Outgoing", CUSTOMER))

    def test_a_customer_who_hides_their_number_keeps_an_id(self):
        call = connect(from_user_id="MX.7")
        del call["from"]
        event = call_events.describe({**value(calls=[call]), "contacts": []}, account="Shop")
        self.assertEqual((event["peer"], event["peer_id"]), ("", "MX.7"))

    def test_an_end_reads_its_status_whatever_its_shape(self):
        for status in ("FAILED", "Failed", ["FAILED"]):
            call = {"id": CALL, "event": "terminate", "direction": "USER_INITIATED", "status": status,
                    "start_time": "1790000000", "end_time": "1790000042", "duration": "42"}
            event = call_events.describe({**value(calls=[call]), "errors": [{"code": 138021}]}, account="Shop")
            self.assertEqual((event["status"], event["duration"], event["error_code"]), ("FAILED", 42, 138021))
            self.assertEqual(event["ended_at"] - event["started_at"], datetime.timedelta(seconds=42))

    def test_an_unknown_direction_is_refused(self):
        with self.assertRaises(webhook_receipts.ReceiptError):
            call_events.describe(value(calls=[connect(direction="SIDEWAYS")]), account="Shop")

    def test_handlers_hear_it_and_a_site_without_one_ignores_it(self):
        with patch.object(frappe, "get_hooks", return_value=[], create=True):
            self.assertEqual(call_events.consume(scoped(value(calls=[connect()])))["reason_code"], "no_call_handler")
        handler = Mock()
        with (patch.object(call_events.identity, "ready", return_value=False),
              patch.object(frappe, "get_hooks", return_value=["app.on_call"], create=True),
              patch.object(frappe, "get_attr", return_value=handler, create=True)):
            self.assertEqual(call_events.consume(scoped(value(calls=[connect()]))), {"state": "Processed"})
        self.assertEqual(handler.call_args.args[0]["call_id"], CALL)

    def test_the_answer_to_may_we_call_you_is_not_a_message(self):
        message = {"from": CUSTOMER, "id": "wamid.1", "type": "interactive", "interactive": {
            "type": "call_permission_reply", "call_permission_reply": {
                "response": "accept", "is_permanent": False, "expiration_timestamp": "1790000000"}}}
        handler = Mock()
        with (patch.object(frappe, "get_hooks", return_value=["app.on_permission"], create=True),
              patch.object(frappe, "get_attr", return_value=handler, create=True)):
            self.assertTrue(call_events.permission_reply(message, account="Shop", phone_id="111001"))
            self.assertFalse(call_events.permission_reply({"type": "text"}, account="Shop", phone_id="111001"))
        event = handler.call_args.args[0]
        self.assertEqual((event["peer"], event["allowed"], event["permanent"]), (CUSTOMER, True, False))
        self.assertIsNotNone(event["until"])


class TestCallingApi(unittest.TestCase):
    def setUp(self):
        self.account = Account(name="Shop", phone_id="111001", app_id="333003", version="v25.0", mode="Live",
                               status="Active", secret="fictional-secret", webhook_verify_token="verify-me")
        self.raw = self.enterContext(patch.object(calling.transport, "raw"))

    def sent(self, index=-1):
        method, url = self.raw.call_args_list[index].args[1:3]
        return method, url, self.raw.call_args_list[index].kwargs

    def test_a_call_to_a_customer_carries_the_offer_and_returns_metas_id(self):
        self.raw.return_value = reply({"messaging_product": "whatsapp", "calls": [{"id": CALL}]})
        self.assertEqual(calling.place(self.account, CUSTOMER, OFFER), CALL)
        method, url, kwargs = self.sent()
        self.assertEqual((method, url), ("POST", "https://graph.facebook.com/v25.0/111001/calls"))
        self.assertEqual(kwargs["json"], {"messaging_product": "whatsapp", "action": "connect", "to": CUSTOMER,
                                          "session": {"sdp_type": "offer", "sdp": OFFER}})
        self.assertFalse(kwargs["allow_redirects"])

    def test_answering_sends_the_same_audio_twice_in_order(self):
        self.raw.return_value = reply({"success": True})
        calling.answer(self.account, CALL, OFFER)
        bodies = [c.kwargs["json"] for c in self.raw.call_args_list]
        self.assertEqual([body["action"] for body in bodies], ["pre_accept", "accept"])
        self.assertEqual(bodies[0]["session"], bodies[1]["session"])
        self.assertEqual(bodies[0]["session"]["sdp_type"], "answer")

    def test_metas_refusal_becomes_a_reason_and_never_its_text(self):
        for code, reason in ((138006, "permission_needed"), (138015, "number_not_eligible"),
                             (131044, "payment_missing"), (999999, "provider_rejected")):
            self.raw.return_value = reply({"error": {"code": code, "message": "private words"}}, 400)
            with self.assertRaises(calling.CallingError) as refused:
                calling.place(self.account, CUSTOMER, OFFER)
            self.assertEqual((refused.exception.reason_code, refused.exception.provider_code), (reason, code))
            self.assertNotIn("private words", str(refused.exception))

    def test_a_network_failure_never_shows_the_token(self):
        self.raw.side_effect = OSError("Bearer fictional-secret")
        with self.assertRaises(calling.CallingError) as failed:
            calling.hang_up(self.account, CALL)
        self.assertEqual(str(failed.exception), "provider_unreachable")
        self.assertIsNone(failed.exception.__cause__)

    def test_bad_input_never_reaches_meta(self):
        for call in (lambda: calling.place(self.account, "+52 555", OFFER),
                     lambda: calling.place(self.account, CUSTOMER, "hello"),
                     lambda: calling.answer(self.account, CALL, "v=0" + "x" * calling.MAX_SDP)):
            with self.assertRaises(calling.CallingError):
                call()
        self.raw.assert_not_called()

    def test_permission_reads_what_can_be_done_now(self):
        self.raw.return_value = reply({"permission": {"status": "temporary", "expiration_time": 1790000000}, "actions": [
            {"action_name": "start_call", "can_perform_action": True},
            {"action_name": "send_call_permission_request", "can_perform_action": False}]})
        self.assertEqual(calling.permission(self.account, CUSTOMER),
                         {"status": "temporary", "expires_at": 1790000000, "can_call": True, "can_ask": False})
        self.assertEqual(self.sent()[2]["params"], {"user_wa_id": CUSTOMER})

    def test_the_number_as_customers_see_it(self):
        self.raw.return_value = reply({"display_phone_number": "+52 669 000 0001", "id": "111001"})
        self.assertEqual(calling.display_number(self.account), "+52 669 000 0001")
        self.assertEqual(self.sent()[1], "https://graph.facebook.com/v25.0/111001")

    def test_listening_keeps_the_webhook_address_and_its_fields(self):
        subscription = {"object": "whatsapp_business_account", "callback_url": "https://shop.example/hook",
                        "fields": [{"name": "messages", "version": "v25.0"}]}
        self.raw.side_effect = [reply({"data": [subscription]}), reply({"success": True})]
        calling.listen(self.account)
        method, url, kwargs = self.sent()
        self.assertEqual((method, url), ("POST", "https://graph.facebook.com/v25.0/333003/subscriptions"))
        self.assertEqual(kwargs["json"], {"object": "whatsapp_business_account", "verify_token": "verify-me",
                                          "callback_url": "https://shop.example/hook", "fields": "messages,calls"})
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer 333003|fictional-secret")

    def test_listening_twice_changes_nothing_and_no_webhook_is_a_reason(self):
        listening = {"object": "whatsapp_business_account", "callback_url": "https://shop.example/hook",
                     "fields": [{"name": "calls"}]}
        self.raw.side_effect = [reply({"data": [listening]}), reply({"data": []})]
        calling.listen(self.account)
        self.assertEqual(self.raw.call_count, 1)
        with self.assertRaises(calling.CallingError) as missing:
            calling.listen(self.account)
        self.assertEqual(missing.exception.reason_code, "webhook_missing")


class TestCallLeavesTheGuard(unittest.TestCase):
    URL = "https://graph.facebook.com/v25.0/111001/calls"
    BODY = {"messaging_product": "whatsapp", "action": "connect", "to": CUSTOMER,
            "session": {"sdp_type": "offer", "sdp": OFFER}}

    def route(self, url=URL, body=None, method="POST"):
        return legacy_outbox._route(method, url, data=None, json_body=body or self.BODY, params=None)

    def test_only_the_exact_call_passes(self):
        self.assertIsNone(self.route())
        for url, body in (
            (self.URL.replace("graph.facebook.com", "evil.invalid"), None),
            (self.URL + "/messages", None), (self.URL.replace("/calls", "/anything"), None),
            (self.URL, {**self.BODY, "type": "text", "text": {"body": "hidden"}}),
            (self.URL, {**self.BODY, "action": "messages"}),
        ):
            with self.subTest(url=url), self.assertRaises(legacy_outbox.LegacySendBlocked):
                self.route(url, body)

    def test_the_question_may_we_call_you_is_a_message_the_outbox_accepts(self):
        ask = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": CUSTOMER, "type": "interactive",
               "interactive": {"type": "call_permission_request", "body": {"text": "¿Podemos llamarte?"},
                               "action": {"name": "call_permission_request"}}}
        body = native_outbox.validate_payload(ask, account_id="111001", peer_id=CUSTOMER)
        self.assertEqual(json.loads(body), ask)
        for change in ({"footer": {"text": "x"}}, {"action": {"name": "call_permission_request", "more": 1}}):
            broken = copy.deepcopy(ask)
            broken["interactive"].update(change)
            with self.assertRaises(ValueError):
                native_outbox.validate_payload(broken, account_id="111001", peer_id=CUSTOMER)

    def test_demo_calls_answer_like_meta(self):
        demo = Account(name="Demo", phone_id="111001", app_id="333003", version="v25.0", mode="Demo", secret=None)
        with patch.object(transport, "_log_demo"):
            self.assertTrue(calling.place(demo, CUSTOMER, OFFER).startswith("wacid.demo-"))
            self.assertTrue(calling.permission(demo, CUSTOMER)["can_call"])
            self.assertTrue(calling.listens(demo))
            calling.write_settings(demo, {"status": "ENABLED"})


if __name__ == "__main__":
    unittest.main()
