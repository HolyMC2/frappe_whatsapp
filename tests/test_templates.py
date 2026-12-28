"""WhatsApp templates: the whole read of Meta's catalogue, its events, the samples and what an app declares."""

import json
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import frappe

from frappe_whatsapp import template_sync as sync
from frappe_whatsapp import template_vars, transport
from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates import whatsapp_templates as controller
from frappe_whatsapp.utils import webhook

T = sync.TEMPLATES
APPROVED = {"status": "APPROVED", "category": "UTILITY", "quality_score": ""}


class Row(frappe._dict):
    """A template record: a dict with the two child-table methods the sync uses."""

    def set(self, key, value):
        self[key] = value

    def append(self, key, value):
        self.setdefault(key, []).append(frappe._dict(value))


class Site:
    """The site's templates and accounts, and Meta behind them."""

    def __init__(self):
        self.accounts = [frappe._dict(name="tienda", url="https://meta.invalid", version="v1", business_id="waba")]
        self.rows, self.jobs, self.news, self.errors, self.calls = {}, [], [], [], []
        self.pages = {}

    def add(self, name, **values):
        row = Row({"name": name, "template_name": name, "actual_name": name, "language_code": "es_MX", "id": f"id-{name}",
                   "whatsapp_account": "tienda", "creation": datetime.now() - timedelta(days=30), **APPROVED, **values})
        self.rows[row.name] = row
        return row

    def _match(self, row, filters):
        for key, wanted in filters.items():
            value, op = row.get(key), "="
            if isinstance(wanted, list):
                op, wanted = wanted
            ok = {
                "=": lambda: value == wanted,
                "in": lambda: value in wanted,
                "not in": lambda: value not in wanted,
                "<": lambda: value < wanted,
                "is": lambda: bool(value) == (wanted == "set"),
            }[op]()
            if not ok:
                return False
        return True

    def get_all(self, doctype, filters=None, **_kwargs):
        if doctype == "WhatsApp Account":
            return self.accounts
        return [frappe._dict(row) for row in self.rows.values() if self._match(row, filters)]

    def get_value(self, doctype, filters, field="name", as_dict=False, **_kwargs):
        if doctype == "WhatsApp Account":
            return next((a for a in self.accounts if a.name == filters), None)
        if isinstance(filters, str):
            return (self.rows.get(filters) or {}).get(field)
        return next((row.get(field) for row in self.rows.values() if self._match(row, filters)), None)

    def exists(self, _doctype, filters):
        return any(self._match(row, filters) for row in self.rows.values())

    def set_value(self, _doctype, name, values):
        self.rows[name].update(values)

    def get_doc(self, doctype, name):
        if doctype == "WhatsApp Account":
            return SimpleNamespace(get_password=lambda *_a, **_k: "token")
        return Row(self.rows[name])

    def write(self, doc, *_args):
        if not doc.get("name"):
            doc.name = f"{doc.template_name}-{doc.language_code}"
        doc.setdefault("creation", datetime.now())
        self.rows[doc.name] = doc

    def api(self, account, method, url, headers=None, data=None):
        self.calls.append((account, method, url))
        answer = next(answer for part, answer in self.pages.items() if part in url)
        if isinstance(answer, Exception):
            raise answer
        return answer


def meta(name, language="es_MX", **values):
    return {"id": f"id-{name}", "name": name, "language": language, "status": "APPROVED", "category": "UTILITY",
            "components": [{"type": "BODY", "text": "Hola {{1}}", "example": {"body_text": [["Ana, de la tienda"]]}}], **values}


class SiteCase(unittest.TestCase):
    def setUp(self):
        self.site = site = Site()
        for target, name, value in (
            (frappe, "get_all", site.get_all), (frappe, "get_doc", site.get_doc),
            (frappe, "new_doc", lambda _doctype: Row(buttons=[])),
            (frappe, "enqueue", lambda method, **kwargs: site.jobs.append(kwargs)),
            (frappe, "get_hooks", lambda name: ["app.hear", "app.broken"] if name == sync.HOOK else []),
            (frappe, "get_attr", lambda path: (lambda *change: site.news.append(change)) if path == "app.hear" else None),
            (frappe, "get_traceback", lambda: "trace"),
            (frappe, "log_error", lambda **kwargs: site.errors.append(kwargs["title"])),
            (frappe.db, "get_value", site.get_value), (frappe.db, "exists", site.exists),
            (frappe.db, "set_value", site.set_value), (frappe.db, "commit", lambda: None),
            (sync, "_write", site.write), (transport, "api", site.api), (transport, "is_demo", lambda _account: False),
        ):
            self.enterContext(patch.object(target, name, value))

    def status(self, name):
        return self.site.rows[name].status


class WholeRead(SiteCase):
    def test_every_page_is_read_and_only_then_what_is_not_listed_is_missing(self):
        self.site.add("vieja")
        self.site.add("nueva", creation=datetime.now() + timedelta(minutes=1))
        self.site.add("retirada", status="RETIRED")
        self.site.pages = {
            "after=p2": {"data": [meta("dos")], "paging": {"cursors": {"after": "p3"}}},
            "limit=": {"data": [meta("uno")], "paging": {"cursors": {"after": "p2"}, "next": "https://meta.invalid/2"}},
        }
        report = sync.sync()
        self.assertEqual(report["read"], ["tienda"])
        self.assertEqual(sorted(report["changed"]), ["dos-es_MX", "uno-es_MX", "vieja"])
        self.assertEqual([self.status(n) for n in ("vieja", "nueva", "retirada")], ["MISSING", "APPROVED", "RETIRED"])
        # one hook that fails never stops the news of the others
        self.assertEqual(len(self.site.news), 3)
        self.assertEqual(self.site.errors, [f"{sync.HOOK}: app.broken failed"] * 3)
        # the same catalogue again is no news
        self.site.news.clear()
        self.assertEqual(sync.sync()["changed"], [])
        self.assertEqual(self.site.news, [])

    def test_a_read_that_breaks_half_way_keeps_what_it_read_and_marks_nothing_missing(self):
        self.site.add("vieja")
        self.site.pages = {
            "after=p2": RuntimeError("timeout"),
            "limit=": {"data": [meta("uno")], "paging": {"cursors": {"after": "p2"}, "next": "x"}},
        }
        with patch.object(transport, "provider_error", return_value={}):
            report = sync.sync()
        self.assertEqual((report["read"], report["failed"]), ([], {"tienda": "timeout"}))
        self.assertEqual(self.status("vieja"), "APPROVED")
        self.assertIn("uno-es_MX", self.site.rows)

    def test_an_empty_answer_marks_nothing_missing(self):
        self.site.add("vieja")
        self.site.pages = {"limit=": {"data": []}}
        sync.sync()
        self.assertEqual(self.status("vieja"), "APPROVED")

    def test_an_account_that_fails_does_not_stop_the_next(self):
        self.site.accounts.append(frappe._dict(name="taller", url="https://meta.invalid", version="v1", business_id="otra"))
        self.site.pages = {"/waba/": RuntimeError("token"), "/otra/": {"data": [meta("uno")]}}
        with patch.object(transport, "provider_error", return_value={"message": "Session has expired"}):
            report = sync.sync()
            sync.daily()
        self.assertEqual((report["read"], report["failed"]), (["taller"], {"tienda": "Session has expired"}))
        self.assertIn("WhatsApp templates: an account was not read", self.site.errors)

    def test_two_languages_of_one_name_are_two_templates(self):
        self.site.add("aviso", id="viejo-id")
        self.site.pages = {"limit=": {"data": [
            {**meta("aviso"), "id": "es"}, {**meta("aviso", "en"), "id": "en"}, {**meta("aviso", "pt_BR"), "id": "pt"}]}}
        sync.sync()
        names = {row.id: (row.template_name, row.actual_name, row.language_code) for row in self.site.rows.values()}
        self.assertEqual(names, {
            "es": ("aviso", "aviso", "es_MX"),
            "en": ("aviso__en", "aviso", "en"),
            "pt": ("aviso__pt_BR", "aviso", "pt_BR"),
        })

    def test_numbers_of_one_business_are_read_once_and_keep_their_templates(self):
        self.site.accounts.append(frappe._dict(name="sucursal", url="https://meta.invalid", version="v1", business_id="waba"))
        self.site.add("uno", whatsapp_account="sucursal")
        self.site.pages = {"limit=": {"data": [meta("uno")]}}
        sync.sync()
        self.assertEqual(len(self.site.calls), 1)
        self.assertEqual(self.site.rows["uno"].whatsapp_account, "sucursal")

    def test_what_meta_says_is_kept(self):
        self.site.pages = {"limit=": {"data": [meta(
            "uno", status="REJECTED", rejected_reason="INVALID_FORMAT", quality_score={"score": "GREEN"},
            components=[
                {"type": "HEADER", "format": "DOCUMENT"}, {"type": "BODY", "text": "Hola"}, {"type": "FOOTER", "text": "pie"},
                {"type": "BUTTONS", "buttons": [
                    {"type": "URL", "text": "Ver", "url": "https://x.invalid/{{1}}", "example": ["https://x.invalid/a"]},
                    {"type": "NEW_KIND", "text": "?"}, {"type": "PHONE_NUMBER", "text": "Llamar", "phone_number": "+52"}]},
            ])]}}
        sync.sync()
        row = self.site.rows["uno-es_MX"]
        self.assertEqual((row.status, row.status_reason, row.quality_score, row.header_type, row.footer),
                         ("REJECTED", "INVALID_FORMAT", "GREEN", "DOCUMENT", "pie"))
        self.assertEqual([(b.button_type, b.sequence, b.get("url_type")) for b in row.buttons],
                         [("Visit Website", 1, "Dynamic"), ("Call Phone", 2, None)])
        self.assertTrue(row.status_changed_on)


class Events(SiteCase):
    def hear(self, field, **value):
        webhook.update_status({"field": field, "value": {"message_template_id": "id-uno", **value}}, ("tienda",))

    def settle(self, **now):
        self.site.pages = {"/id-uno?": {"id": "id-uno", **APPROVED, **now} if now else RuntimeError("down")}
        jobs, self.site.jobs = self.site.jobs, []
        for job in jobs:
            self.assertTrue(job["enqueue_after_commit"])
            sync.settle(job["name"], job["before"])

    def test_state_category_and_quality_are_heard(self):
        self.site.add("uno")
        self.hear(sync.STATUS_EVENT, event="PAUSED", reason="NONE")
        self.settle(status="PAUSED")
        self.hear(sync.CATEGORY_EVENT, previous_category="UTILITY", new_category="MARKETING")
        self.settle(status="PAUSED", category="MARKETING")
        self.hear(sync.QUALITY_EVENT, previous_quality_score="GREEN", new_quality_score="RED")
        self.settle(status="PAUSED", category="MARKETING", quality_score={"score": "RED"})
        self.assertEqual([after for _name, _before, after in self.site.news], [
            {"status": "PAUSED", "category": "UTILITY", "quality_score": ""},
            {"status": "PAUSED", "category": "MARKETING", "quality_score": ""},
            {"status": "PAUSED", "category": "MARKETING", "quality_score": "RED"},
        ])

    def test_the_receipt_of_each_event_is_consumed(self):
        account = frappe._dict(name="tienda", status="Active", app_id="app")
        for field, state in ((sync.STATUS_EVENT, "Processed"), (sync.QUALITY_EVENT, "Processed"),
                             (sync.CATEGORY_EVENT, "Processed"), ("account_alerts", "Ignored")):
            change = {"field": field, "value": {}}
            receipt = SimpleNamespace(app_id="app", event_type=field, payload=json.dumps({"business_id": "waba", "change": change}))
            scoped = SimpleNamespace(business_id="waba", change=change, accounts=("tienda",))
            with (
                patch.object(webhook.signature, "_accounts", return_value=[account]),
                patch.object(webhook.signature, "_secret", return_value="s"),
                patch.object(webhook.signature, "scope_payload", return_value=[scoped]),
                patch.object(webhook.identity, "learn_from_change", return_value=None),
                patch.object(webhook, "process_change") as process,
            ):
                self.assertEqual((field, webhook.consume_receipt(receipt)["state"], process.called), (field, state, state == "Processed"))

    def test_the_same_event_twice_is_no_news(self):
        self.site.add("uno")
        self.hear(sync.STATUS_EVENT, event="REJECTED", reason="INVALID_FORMAT")
        self.settle(status="REJECTED", rejected_reason="INVALID_FORMAT")
        self.hear(sync.STATUS_EVENT, event="REJECTED", reason="INVALID_FORMAT")
        self.assertEqual((self.site.jobs, len(self.site.news)), ([], 1))

    def test_events_out_of_order_end_in_what_meta_says_now(self):
        self.site.add("uno")
        self.hear(sync.STATUS_EVENT, event="APPROVED")
        self.hear(sync.STATUS_EVENT, event="PAUSED")
        self.settle(status="APPROVED")
        self.assertEqual((self.status("uno"), self.site.news), ("APPROVED", []))

    def test_without_an_answer_the_event_stands(self):
        self.site.add("uno")
        self.hear(sync.STATUS_EVENT, event="DISABLED")
        self.settle()
        self.assertEqual((self.status("uno"), len(self.site.news)), ("DISABLED", 1))

    def test_what_is_not_a_state_or_names_no_template_writes_nothing(self):
        self.site.add("uno")
        self.site.add("sin_id", id="")
        self.hear(sync.STATUS_EVENT, event="FLAGGED")
        self.hear(sync.STATUS_EVENT, event="PAUSED", message_template_id=None)
        self.hear(sync.STATUS_EVENT, event="PAUSED", message_template_id="de-otra-cuenta")
        self.assertEqual((self.site.jobs, self.status("uno"), self.status("sin_id")), ([], "APPROVED", "APPROVED"))

    def test_a_template_put_away_stays_away_and_comes_back_as_it_is_now(self):
        self.site.add("uno")
        self.assertEqual(sync.retire("uno"), "APPROVED")
        self.assertEqual(sync.retire("uno"), "RETIRED")
        self.hear(sync.STATUS_EVENT, event="PAUSED")
        self.assertEqual((self.status("uno"), self.site.jobs), ("RETIRED", []))
        sync.unretire("uno", "APPROVED")
        self.settle(status="PAUSED")
        self.assertEqual(self.status("uno"), "PAUSED")
        sync.unretire("uno", "APPROVED")
        self.assertEqual((self.status("uno"), self.site.jobs), ("PAUSED", []))


class Contract(unittest.TestCase):
    def test_samples_in_both_forms(self):
        self.assertEqual(template_vars.samples("Ana, RO-1"), ["Ana", "RO-1"])
        self.assertEqual(template_vars.samples('["Ana, de la tienda", "RO-1"]'), ["Ana, de la tienda", "RO-1"])
        self.assertEqual(template_vars.samples("[Ana], RO-1"), ["[Ana]", "RO-1"])
        self.assertEqual(template_vars.samples(None), [])
        self.assertEqual(template_vars.samples(template_vars.samples_text(["Ana, sí", 3])), ["Ana, sí", "3"])
        self.assertIsNone(template_vars.samples_text([]))

    def test_an_app_declares_variables_alone_or_the_whole_need(self):
        declared = {
            "viejo": "customer_first_name,order_total",
            "nuevo": {"variables": ["a", "b"], "funcion": "Aviso", "textos": {"es": "x"}},
            "sin_funcion": {"variables": "a"},
        }
        with patch.object(frappe, "get_hooks", return_value=["app.DEFAULTS"]), patch.object(frappe, "get_attr", return_value=declared):
            self.assertEqual(template_vars.default_mappings(),
                             {"viejo": "customer_first_name,order_total", "nuevo": "a,b", "sin_funcion": "a"})
            needs = template_vars.needs()
        self.assertEqual(list(needs), ["nuevo"])
        self.assertEqual((needs["nuevo"]["variables"], needs["nuevo"]["categoria"], needs["nuevo"]["ajuste"]), (["a", "b"], "UTILITY", None))

    def test_a_need_says_what_meta_would_refuse_in_its_texts(self):
        good = {"variables": "a,b", "ejemplos": ["Ana", "7"], "textos": {"es": "Hola {{1}}, tu folio {{2}} está listo."}}
        self.assertEqual(template_vars.need_problems("aviso", good), [])
        bad = {"variables": ["a", "b"], "ejemplos": ["Ana"], "textos": {
            "es": "{{1}}, tu folio {{2}} está listo.", "en": "Hi {{1}}, your ticket is {{2}}.", "pt": "Oi {{1}}, pronto."}}
        self.assertEqual(template_vars.need_problems("aviso", bad), [
            "aviso: one sample per variable",
            "aviso es: a variable opens or closes the text",
            "aviso en: a variable opens or closes the text",
            "aviso pt: its variables are not 1 to 2",
        ])
        self.assertEqual(template_vars.need_problems("vacio", {"variables": ""}), ["vacio: no text to create it with"])


class Payload(unittest.TestCase):
    """What is asked of Meta, with nothing sent."""

    def template(self, **values):
        base = {"doctype": T, "name": "uno-es", "actual_name": "uno", "category": "UTILITY", "template": "Hola {{1}}",
                "sample_values": '["Ana, sí"]', "header_type": None, "footer": None, "buttons": [], "id": "77",
                "status": "APPROVED", "whatsapp_account": "tienda", "meta": SimpleNamespace(has_field=lambda _field: False)}
        return controller.WhatsAppTemplates({**base, **values})

    def test_body_document_buttons_and_codes(self):
        button = frappe._dict(button_type="Visit Website", button_label="Ver", website_url="https://x.invalid/{{1}}",
                              url_type="Dynamic", example_url="https://x.invalid/a")
        doc = self.template(header_type="DOCUMENT", footer="pie", buttons=[button], _media_id="h-1")
        self.assertEqual(doc.components(), [
            {"type": "BODY", "text": "Hola {{1}}", "example": {"body_text": [["Ana, sí"]]}},
            {"type": "header", "format": "DOCUMENT", "example": {"header_handle": ["h-1"]}},
            {"type": "FOOTER", "text": "pie"},
            {"type": "BUTTONS", "buttons": [{"type": "URL", "text": "Ver", "url": "https://x.invalid/{{1}}", "example": ["https://x.invalid/a"]}]},
        ])
        with self.assertRaisesRegex(frappe.ValidationError, "needs an example file"):
            self.template(header_type="DOCUMENT").components()
        code = self.template(category="AUTHENTICATION").components()
        self.assertEqual(code[1]["buttons"], [{"type": "OTP", "otp_type": "COPY_CODE"}])
        self.assertNotIn("text", json.dumps(code))

    def test_what_still_points_at_it_is_asked_before_meta(self):
        class LinkExistsError(Exception):
            pass

        doc = self.template()
        account = SimpleNamespace(get_password=lambda *_a: "token", url="https://meta.invalid", version="v1", business_id="waba", app_id="app")
        with (
            patch.object(controller, "check_if_doc_is_linked", side_effect=LinkExistsError) as linked,
            patch.object(controller, "check_if_doc_is_dynamically_linked"),
            patch.object(transport, "api") as api,
            patch.object(frappe, "get_doc", return_value=account),
        ):
            with self.assertRaises(LinkExistsError):
                doc.on_trash()
            api.assert_not_called()
            linked.side_effect = None
            doc.on_trash()
            self.assertEqual(api.call_args.args[1:], ("DELETE", "https://meta.invalid/v1/waba/message_templates?name=uno&hsm_id=77"))
            # Meta no longer has it: only the record goes
            api.reset_mock()
            doc.status = sync.MISSING
            doc.on_trash()
            api.assert_not_called()


if __name__ == "__main__":
    unittest.main()
