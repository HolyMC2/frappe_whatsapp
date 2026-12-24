"""Customers without a visible phone number: Meta's own examples, received, answered and told apart."""

import copy
import json
import pathlib
import time
import unittest
from unittest.mock import Mock, patch

import frappe

from frappe_whatsapp import (
    call_events, calling, channel, coexistence, customer_activity, identity, legacy_outbox, native_outbox, native_signals,
    transport, webhook_receipts,
)
from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_message.whatsapp_message import WhatsAppMessage
from frappe_whatsapp.frappe_whatsapp.tests.fakes import Account, Response
from frappe_whatsapp.utils import signature, webhook
from test_inbound import process_inbound

FIXTURES = json.loads((pathlib.Path(identity.__file__).parent / "frappe_whatsapp/tests/fixtures/username_webhooks.json").read_text())
SHEENA = "US.13491208655302741918"
NUMBER = "16505551234"
PHONE_ID = "106540352242922"
WABA = "102290129340398"


def change(name):
    return copy.deepcopy(FIXTURES[name]["entry"][0]["changes"][0])


def scoped(name):
    return signature.ScopedChange(WABA, "app-a", ("Shop",), change(name))


def message(name):
    return change(name)["value"]["messages"][0]


class TestUserId(unittest.TestCase):
    def test_the_two_documented_shapes_and_nothing_else(self):
        for value in (SHEENA, "US.ENT.11815799212886844830", "MX.abcDEF123"):
            self.assertTrue(identity.is_user_id(value), value)
        for value in (NUMBER, "+16505551234", "us.1349", "US1349", "US.", "US.13 49", "US.1349\n", "US." + "1" * 129, "", None, 5):
            self.assertFalse(identity.is_user_id(value), value)

    def test_its_digits_are_nobodys_phone(self):
        self.assertEqual(identity.digits("+1 650-555-1234"), NUMBER)
        self.assertEqual(identity.digits("US.6505551234"), "")
        with patch.object(channel, "site_region", return_value="US"):
            self.assertIsNone(channel.wa_digits("US.6505551234"))
            self.assertEqual(channel.wa_digits("+1 650-253-0000"), "16502530000")

    def test_a_request_names_a_number_and_a_user_id_in_different_fields(self):
        self.assertEqual(identity.address(NUMBER), {"to": NUMBER})
        self.assertEqual(identity.address(SHEENA), {"recipient": SHEENA})


class TestReceive(unittest.TestCase):
    """The rows a notice becomes, through the real consumer."""

    def setUp(self):
        self.enterContext(patch.object(channel, "remember_display_number"))

    def rows(self, name, phone=""):
        with patch.object(identity, "ready", return_value=True), patch.object(identity, "phone_of", return_value=phone):
            return process_inbound(change(name))

    def test_a_customer_with_a_username_only(self):
        rows, snapshots = self.rows("incoming_username_only")
        self.assertEqual([(r["from"], r["wa_user_id"], r["profile_name"], r["message"]) for r in rows],
                         [("", SHEENA, "Sheena Nelson", "Does it come in another color?")])
        self.assertEqual((snapshots[0]["from"], snapshots[0]["user_id"]), ("", SHEENA))

    def test_the_number_known_from_before_puts_them_in_their_own_chat(self):
        rows, _snapshots = self.rows("incoming_username_only", phone=NUMBER)
        self.assertEqual((rows[0]["from"], rows[0]["wa_user_id"]), (NUMBER, SHEENA))

    def test_number_and_user_id_together(self):
        rows, _snapshots = self.rows("incoming_with_number")
        self.assertEqual((rows[0]["from"], rows[0]["wa_user_id"], rows[0]["profile_name"]), (NUMBER, SHEENA, "Sheena Nelson"))

    def test_a_notice_without_user_ids_makes_the_row_it_always_made(self):
        rows, snapshots = process_inbound(change("incoming_before_user_ids"))
        self.assertEqual(rows[0], {
            "doctype": "WhatsApp Message", "type": "Incoming", "from": NUMBER, "wa_user_id": None,
            "message": "Does it come in another color?", "message_id": message("incoming_before_user_ids")["id"],
            "reply_to_message_id": None, "is_reply": False, "content_type": "text", "profile_name": "Sheena Nelson",
            "whatsapp_account": "account-a", "name": "message-row-0"})
        self.assertEqual(snapshots[0]["from"], NUMBER)

    def test_a_username_stands_in_for_a_missing_name(self):
        self.assertEqual(identity.display_name({"profile": {"username": "realsheenanelson"}}), "@realsheenanelson")
        self.assertIsNone(identity.display_name({}))

    def test_without_the_column_the_message_waits_instead_of_losing_its_author(self):
        with (patch.object(identity, "ready", return_value=False), patch.object(identity, "phone_of", return_value=""),
              self.assertRaisesRegex(webhook_receipts.ReceiptError, "customer_id_schema_unavailable")):
            process_inbound(change("incoming_username_only"))

    def test_a_shared_card_is_read_in_the_chat(self):
        rows, _snapshots = self.rows("card_shared")
        self.assertEqual((rows[0]["content_type"], rows[0]["message"], rows[0]["from"]), ("contact", "Pablo M. · +1 650-555-9999", ""))

    def test_the_receipt_keeps_the_senders_own_contact(self):
        for name in ("incoming_username_only", "incoming_with_number", "incoming_before_user_ids"):
            batch = scoped(name)
            batch.change["value"]["contacts"].append({"user_id": "US.777", "wa_id": "15550001111", "profile": {"name": "Other"}})
            atom = list(webhook.receipt_events(batch))[0]["payload"]["change"]["value"]
            self.assertEqual([c["profile"]["name"] for c in atom["contacts"]], ["Sheena Nelson"], name)

    def test_who_writes_is_marked_until_a_worker_reads_it(self):
        for name, sender in (("incoming_username_only", SHEENA), ("incoming_with_number", NUMBER)):
            values = {"provider": "WhatsApp", "event_type": "message", "payload": {"change": change(name)}}
            self.assertEqual(webhook_receipts._sender(values), sender)


class TestSharedNumber(unittest.TestCase):
    def test_only_the_share_button_says_whose_number_it_is(self):
        self.assertEqual(identity.shared_number(message("number_shared")), NUMBER)
        # A card sent from the contact list can be anybody's: taking it as the sender's would open that person's orders to them.
        self.assertEqual(identity.shared_number(message("card_shared")), "")

    def test_an_unclear_card_is_nobodys(self):
        for spoil in (lambda c: c.append(c[0]), lambda c: c[0]["phones"].append(c[0]["phones"][0]),
                      lambda c: c[0]["phones"][0].pop("wa_id"), lambda c: c[0].pop("origin"), lambda c: c.clear()):
            card = message("number_shared")
            spoil(card["contacts"])
            self.assertEqual(identity.shared_number(card), "")


class TestLearn(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(identity, "ready", return_value=True))
        self.learn = self.enterContext(patch.object(identity, "learn", side_effect=lambda *a, **k: frappe._dict(
            phone=k.get("phone") or "", number_is_new=False)))

    def learned(self, name):
        self.learn.reset_mock()
        seen = identity.learn_from_change(WABA, change(name)["value"])
        return seen, self.learn.call_args

    def test_what_each_notice_teaches(self):
        for name, phone in (("incoming_username_only", ""), ("incoming_with_number", NUMBER), ("number_shared", NUMBER),
                            ("card_shared", ""), ("delivered_to_phone", NUMBER), ("delivered_to_user_id", "")):
            seen, call = self.learned(name)
            self.assertEqual((call.args, call.kwargs["phone"], seen.user_id), ((WABA, SHEENA), phone, SHEENA), name)

    def test_notices_that_teach_nothing(self):
        for name in ("incoming_before_user_ids", "failed_to_phone"):
            self.assertEqual(self.learned(name), (None, None), name)
        group = change("delivered_to_phone")["value"]
        group["statuses"][0]["recipient_type"] = "group"
        self.assertIsNone(identity.learn_from_change(WABA, group))

    def test_a_new_phone_gives_a_new_id_tied_to_the_old_one(self):
        with patch.object(identity, "_row", return_value=frappe._dict(username="sheena", profile_name="Sheena Nelson")):
            seen, call = self.learned("user_id_changed")
        self.assertEqual(seen.user_id, "US.99991208655302741918")
        self.assertEqual((call.kwargs["replaces"], call.kwargs["profile_name"]), (SHEENA, "Sheena Nelson"))


class TestLearnRow(unittest.TestCase):
    def test_the_number_is_new_once(self):
        with (patch.object(identity, "_row", return_value=frappe._dict(phone="", profile_name="Sheena")),
              patch.object(frappe.db, "set_value") as write, patch.object(frappe.db, "sql") as others):
            self.assertEqual(identity.learn(WABA, SHEENA, phone=NUMBER, profile_name="Sheena"), {"phone": NUMBER, "number_is_new": True})
        self.assertEqual(write.call_args.args[2], {"phone": NUMBER})
        self.assertEqual(others.call_args.args[1], (WABA, NUMBER, SHEENA))
        with patch.object(identity, "_row", return_value=frappe._dict(phone=NUMBER)):
            self.assertEqual(identity.learn(WABA, SHEENA, phone=NUMBER), {"phone": NUMBER, "number_is_new": False})
            self.assertEqual(identity.learn(WABA, SHEENA), {"phone": NUMBER, "number_is_new": False})


class TestReceiptOrder(unittest.TestCase):
    def consume(self, name, seen):
        steps = []
        receipt = frappe._dict(app_id="app-a", event_type="message", payload=json.dumps({"business_id": WABA, "change": change(name)}))
        shop = Account(name="Shop", app_id="app-a", secret="s", business_id=WABA, phone_id=PHONE_ID, status="Active", mode="Live")
        with (patch.object(signature, "_accounts", return_value=[shop]), patch.object(signature, "_secret", return_value="s"),
              patch.object(identity, "learn_from_change", side_effect=lambda *a: steps.append("learn") or seen),
              patch.object(identity, "number_known", side_effect=lambda *a: steps.append("number")),
              patch.object(customer_activity, "consume_customer_activity", side_effect=lambda *a: steps.append("control") or {}),
              patch.object(webhook, "process_change", side_effect=lambda *a: steps.append("rows"))):
            return webhook.consume_receipt(receipt), steps

    def test_a_number_that_arrives_reaches_the_earlier_rows_after_the_conversation(self):
        seen = frappe._dict(user_id=SHEENA, phone=NUMBER, number_is_new=True)
        self.assertEqual(self.consume("number_shared", seen)[1], ["learn", "control", "number", "rows"])
        self.assertEqual(self.consume("incoming_username_only", frappe._dict(number_is_new=False))[1], ["learn", "control", "rows"])

    def test_a_changed_id_is_kept_and_is_not_a_message(self):
        result, steps = self.consume("user_id_changed", frappe._dict(user_id="US.9", phone="", number_is_new=False))
        self.assertEqual((result, steps), ({"state": "Processed", "reason_code": "customer_id_changed"}, ["learn"]))
        self.assertEqual(self.consume("user_id_changed", None)[0]["state"], "Ignored")


class TestSend(unittest.TestCase):
    TEXT = {"messaging_product": "whatsapp", "recipient_type": "individual", "type": "text", "text": {"body": "Sí"}}

    def valid(self, payload, peer):
        return json.loads(native_outbox.validate_payload(payload, account_id=PHONE_ID, peer_id=peer))

    def test_each_peer_is_addressed_in_its_own_field_only(self):
        for peer in (NUMBER, SHEENA):
            payload = {**self.TEXT, **identity.address(peer)}
            self.assertEqual(self.valid(payload, peer), payload)
        for payload, peer in (({"to": SHEENA}, SHEENA), ({"recipient": NUMBER}, NUMBER), ({"to": NUMBER, "recipient": SHEENA}, SHEENA),
                              ({"recipient": "US.1"}, SHEENA), ({"to": NUMBER}, SHEENA), ({"recipient": SHEENA}, NUMBER), ({}, SHEENA)):
            with self.assertRaises(ValueError, msg=str(payload)):
                self.valid({**self.TEXT, **payload}, peer)

    def test_the_question_for_their_number_is_the_documented_one(self):
        ask = {"messaging_product": "whatsapp", "recipient_type": "individual", "recipient": SHEENA, "type": "interactive",
               "interactive": {"type": "request_contact_info", "body": {"text": "¿Nos compartes tu número?"},
                               "action": {"name": "request_contact_info"}}}
        self.assertEqual(self.valid(ask, SHEENA), ask)
        for spoil in ({"action": {"name": "call_permission_request"}}, {"footer": {"text": "x"}}):
            with self.assertRaises(ValueError):
                self.valid({**ask, "interactive": {**ask["interactive"], **spoil}}, SHEENA)

    def classify(self, payload, peer):
        return native_outbox._classify(Response(payload=payload), peer, time.monotonic() + 30)

    def test_metas_documented_replies_prove_their_recipient(self):
        for name, peer, state in (("reply_to_user_id", SHEENA, "Accepted"), ("reply_to_phone", "+16505551234", "Accepted")):
            self.assertEqual(self.classify(FIXTURES[name], peer)["state"], state)
        parent = {"messaging_product": "whatsapp", "contacts": [{"input": "US.ENT.1"}], "messages": [{"id": "wamid.abc"}]}
        self.assertEqual(self.classify(parent, "US.ENT.1")["state"], "Accepted")
        with self.assertRaises(ValueError):
            self.classify(FIXTURES["reply_to_user_id"], "US.2")

    def test_the_synchronous_path_lets_the_same_body_out(self):
        url = f"https://graph.facebook.com/v25.0/{PHONE_ID}/messages"
        body = {**self.TEXT, "recipient": SHEENA}
        with patch.object(frappe, "get_installed_apps", return_value=[]), patch.object(legacy_outbox, "_account") as account:
            with legacy_outbox.guard_transport_send("Shop", "POST", url, json_body=body) as frozen:
                self.assertEqual(json.loads(frozen), body)
            account.assert_called_once()
            for bad in ({"recipient": NUMBER}, {"to": SHEENA}, {"to": NUMBER, "recipient": SHEENA}):
                with self.assertRaises(legacy_outbox.LegacySendBlocked, msg=str(bad)):
                    with legacy_outbox.guard_transport_send("Shop", "POST", url, json_body={**self.TEXT, **bad}):
                        self.fail("let out")
        self.assertEqual(transport._demo_payload("POST", url, body)["contacts"], [{"input": SHEENA, "user_id": SHEENA}])

    def message_row(self, **values):
        doc = WhatsAppMessage({"doctype": "WhatsApp Message", "type": "Outgoing", "content_type": "text", "message": "Sí",
                               "whatsapp_account": "Shop", "message_type": "Manual", "wa_user_id": None, **values})
        for field in ("attach", "is_reply", "template", "message_id"):
            doc.__dict__.setdefault(field, None)
        return doc

    def test_a_producers_user_id_leaves_the_phone_field(self):
        for known in ("", NUMBER):
            doc = self.message_row(to=SHEENA)
            with patch.object(frappe.db, "get_value", return_value=WABA), patch.object(identity, "phone_of", return_value=known):
                doc.name_recipient()
            self.assertEqual((doc.to, doc.wa_user_id, doc._recipient()), (known, SHEENA, known or SHEENA))
        plain = self.message_row(to="+16505551234")
        plain.name_recipient()
        self.assertEqual((plain.to, plain.wa_user_id, plain._recipient()), ("+16505551234", None, NUMBER))

    def test_the_transcript_of_an_accepted_send(self):
        intent = frappe._dict(provider="WhatsApp", state="Accepted", provider_message_id="wamid.1", peer_id=SHEENA, account_id=PHONE_ID)
        made = []
        with (patch.object(frappe.db, "exists", return_value=False), patch.object(frappe.db, "has_column", return_value=False),
              patch.object(frappe, "get_doc", side_effect=lambda values: made.append(values) or Mock()),
              patch.object(identity, "business_of", return_value=WABA), patch.object(identity, "phone_of", return_value="")):
            native_outbox.project_accepted(intent, {"type": "text", "text": {"body": "Sí"}}, name="n", whatsapp_account="Shop")
        self.assertEqual((made[0]["to"], made[0]["wa_user_id"]), ("", SHEENA))

    def test_read_marks_are_for_their_own_message(self):
        talk = frappe._dict(peer_id=SHEENA, account_record="Shop")
        for row, own in (({"from": "", "wa_user_id": SHEENA}, True), ({"from": NUMBER, "wa_user_id": SHEENA}, True),
                         ({"from": NUMBER, "wa_user_id": "US.2"}, False)):
            with patch.object(frappe.db, "get_values", return_value=[frappe._dict(whatsapp_account="Shop", **row)]):
                self.assertEqual(native_signals._customer_message(talk, "wamid.1"), own)


class TestStatus(unittest.TestCase):
    def test_the_row_is_found_by_whoever_it_was_sent_to(self):
        with patch.object(identity, "ready", return_value=True):
            for name, lookups in (("delivered_to_user_id", [{"wa_user_id": SHEENA}]),
                                  ("delivered_to_phone", [{"to": NUMBER}, {"wa_user_id": SHEENA}]),
                                  ("failed_to_phone", [{"to": NUMBER}])):
                self.assertEqual(webhook._status_lookups(change(name)["value"]["statuses"][0]), lookups, name)


class TestEcho(unittest.TestCase):
    def test_an_answer_from_the_shops_phone_to_a_hidden_number(self):
        events = list(coexistence.echo_events(scoped("echo_username_only")))
        self.assertEqual(len(events), 1)
        atom = events[0]["payload"]["change"]["value"]
        self.assertNotIn("contacts", atom)
        # The worker reads the atom back and must arrive at the same receipt.
        again = signature.ScopedChange(WABA, "app-a", ("Shop",), events[0]["payload"]["change"])
        self.assertEqual(list(coexistence.echo_events(again)), events)

    def test_a_number_still_makes_the_same_receipt_with_or_without_contacts(self):
        batch = scoped("echo_username_only")
        echo = batch.change["value"]["message_echoes"][0]
        echo["to"] = NUMBER
        with_contacts = list(coexistence.echo_events(batch))
        del batch.change["value"]["contacts"], echo["to_user_id"]
        self.assertEqual(list(coexistence.echo_events(batch))[0]["event_id"], with_contacts[0]["event_id"])

    def test_our_own_send_is_known_by_either_name(self):
        shop = frappe._dict(name="Shop")
        echo = change("echo_username_only")["value"]["message_echoes"][0]
        with patch.object(identity, "ready", return_value=True), patch.object(frappe.db, "sql", return_value=[]) as sql:
            for to, values in ((None, (SHEENA,)), (NUMBER, (NUMBER, SHEENA))):
                coexistence._local_echo(shop, {**echo, "to": to})
                self.assertEqual(sql.call_args.args[1], ("Shop", *values, echo["id"]))
                self.assertEqual(sql.call_args.args[0].count("%s"), len(values) + 2)

    def test_nobody_named_is_refused(self):
        batch = scoped("echo_username_only")
        del batch.change["value"]["message_echoes"][0]["to_user_id"]
        with self.assertRaisesRegex(webhook_receipts.ReceiptError, "echo_invalid_number"):
            list(coexistence.echo_events(batch))

    def test_the_row_carries_both_names_in_their_fields(self):
        shop = frappe._dict(business_id=WABA)
        echo = change("echo_username_only")["value"]["message_echoes"][0]
        with patch.object(identity, "ready", return_value=True), patch.object(identity, "phone_of", return_value=""):
            self.assertEqual(coexistence._customer_fields(shop, echo), {"to": "", "wa_user_id": SHEENA})
        self.assertEqual(coexistence._customer_fields(shop, {"to": NUMBER}), {"to": NUMBER})


class TestCalls(unittest.TestCase):
    def setUp(self):
        self.account = Account(name="Shop", phone_id=PHONE_ID, app_id="333003", version="v25.0", mode="Live", status="Active", secret="s")

    def test_a_call_and_its_permission_name_the_user_id(self):
        ok = Mock(status_code=200, json=Mock(return_value={"calls": [{"id": "wacid.1"}]}))
        with patch.object(calling.transport, "raw", return_value=ok) as raw:
            calling.place(self.account, SHEENA, "v=0\r\n")
            self.assertEqual(raw.call_args.kwargs["json"]["recipient"], SHEENA)
            self.assertNotIn("to", raw.call_args.kwargs["json"])
            calling.permission(self.account, SHEENA)
            self.assertEqual(raw.call_args.kwargs["params"], {"recipient": SHEENA})
            calling.permission(self.account, NUMBER)
            self.assertEqual(raw.call_args.kwargs["params"], {"user_wa_id": NUMBER})

    def test_the_guard_lets_out_the_call_and_the_question_and_no_batch(self):
        base = f"https://graph.facebook.com/v25.0/{PHONE_ID}"
        call = {"messaging_product": "whatsapp", "action": "connect", "recipient": SHEENA, "session": {}}
        for method, url, kwargs in (("POST", f"{base}/calls", {"json_body": call}),
                                    ("GET", f"{base}/call_permissions", {"params": {"recipient": SHEENA}})):
            with legacy_outbox.guard_transport_send("Shop", method, url, **kwargs) as frozen:
                self.assertIsNone(frozen)
        for method, url, params in (("GET", f"{base}/other", {"recipient": SHEENA}), ("POST", f"{base}/call_permissions", {"recipient": SHEENA}),
                                    ("GET", f"{base}/call_permissions", {"recipient": SHEENA, "method": "POST"}),
                                    ("GET", f"{base}/call_permissions", {"recipient": NUMBER})):
            with self.assertRaises(legacy_outbox.LegacySendBlocked):
                with legacy_outbox.guard_transport_send("Shop", method, url, params=params):
                    self.fail("let out")

    def test_a_call_takes_the_number_given_before(self):
        event = {"peer": "", "peer_id": SHEENA, "profile_name": "Sheena", "username": ""}
        with (patch.object(identity, "ready", return_value=True),
              patch.object(identity, "learn", return_value=frappe._dict(phone=NUMBER, number_is_new=False))):
            call_events._remember(WABA, event)
        self.assertEqual(event["peer"], NUMBER)
