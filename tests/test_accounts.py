"""Read-only health boundary: provider doubles and rollback-only SQL evidence.

Merged here: test_channel.py, test_ticket_number.py, test_flow_builder.py.
- test_channel: One site-wide WhatsApp channel: API when connected, wa.me otherwise, never both.
- test_ticket_number: The shop's WhatsApp on its tickets: learned from Meta's messages, typed number first, switchable.
- test_flow_builder: A caller's field spec as WhatsApp Flow rows: Meta limits, screen ids, no Meta call.
"""

import json
import unittest
import uuid
from unittest.mock import Mock, patch

import frappe

from frappe_whatsapp import account_health as health
from frappe_whatsapp.frappe_whatsapp.tests.fakes import Response
from urllib.parse import unquote

from frappe_whatsapp import channel
from frappe_whatsapp.patches import unify_channel_mode

from frappe_whatsapp import flow_builder




class TestAccountHealth(unittest.TestCase):
    def setUp(self):
        self.account = frappe._dict(name="fictional-health", modified="2026-09-09 12:00:00", phone_id="111001",
            business_id="222002", app_id="333003", mode="Live", status="Active", version="v25.0",
            url="https://evil.invalid/do-not-use", webhook_verify_token="private-verify-token")
        self.account.check_permission = Mock()
        self.account.get_password = Mock(return_value="fictional-secret-token")
        self.enterContext(patch.object(frappe, "session", frappe._dict(user="health@example.invalid")))
        self.enabled = self.enterContext(patch.object(frappe.db, "get_value", return_value=1))
        self.roles = self.enterContext(patch.object(frappe.db, "get_values", return_value=[("manager-row",)]))
        self.load = self.enterContext(patch.object(frappe, "get_doc", return_value=self.account))
        self.sql = self.enterContext(patch.object(frappe.db, "sql", side_effect=self.query))
        self.tables = self.enterContext(patch.object(frappe.db, "table_exists", return_value=True))
        self.enterContext(patch.object(frappe, "get_installed_apps", return_value=["crm", "frappe_whatsapp"]))
        self.http = self.enterContext(patch.object(health.transport, "raw", return_value=self.success()))
        self.log = self.enterContext(patch.object(frappe, "log_error"))
        self.commit = self.enterContext(patch.object(frappe.db, "commit"))
        self.write = self.enterContext(patch.object(frappe.db, "set_value"))
        self.encrypted = [("token",), ("app_secret",)]

    def query(self, sql, values=None, **kwargs):
        if "`__Auth`" in sql:
            return self.encrypted
        return []

    def success(self, quality="GREEN", phone="111001"):
        return Response(payload={"id": phone, "quality_rating": quality})

    def view(self, remote=False):
        result = (health.check_phone if remote else health.get_health)(self.account.name, self.account.modified)
        self.log.assert_not_called(); self.commit.assert_not_called(); self.write.assert_not_called()
        serialized = json.dumps(result)
        self.assertNotIn("private-verify-token", serialized)
        self.assertNotIn("fictional-secret-token", serialized)
        self.assertNotIn("evil.invalid", serialized)
        return result

    def test_current_manager_and_saved_account_are_read_before_any_evidence(self):
        self.view()
        self.enabled.assert_called_once_with("User", "health@example.invalid", "enabled", for_update=True)
        self.roles.assert_called_once_with("Has Role", {"parent": "health@example.invalid", "parenttype": "User",
            "parentfield": "roles", "role": "System Manager"}, "name", for_update=True)
        self.load.assert_called_once_with("WhatsApp Account", "fictional-health", for_update=True)
        self.account.check_permission.assert_called_once_with("read")
        self.http.assert_not_called(); self.account.get_password.assert_not_called()

    def test_guest_disabled_and_revoked_manager_never_read_account_or_remote(self):
        frappe.session.user = "Guest"
        with self.assertRaises(frappe.PermissionError): self.view(True)
        self.enabled.assert_not_called()
        frappe.session.user = "health@example.invalid"
        self.enabled.return_value = 0
        with self.assertRaises(frappe.PermissionError): self.view(True)
        self.enabled.return_value = 1; self.roles.return_value = []
        with patch.object(frappe, "get_roles", return_value=["System Manager"]):
            with self.assertRaises(frappe.PermissionError): self.view(True)
        self.load.assert_not_called(); self.sql.assert_not_called(); self.http.assert_not_called()

    def test_stale_saved_revision_missing_account_and_permission_denial_do_not_check(self):
        for revision in (None, "nonsense", "2026-09-09 11:59:59"):
            with self.assertRaises(frappe.ValidationError): health.check_phone(self.account.name, revision)
        self.account.check_permission.side_effect = frappe.PermissionError("no access")
        with self.assertRaises(frappe.PermissionError): self.view(True)
        self.load.side_effect = frappe.DoesNotExistError("missing")
        with self.assertRaises(frappe.DoesNotExistError): self.view(True)
        self.http.assert_not_called(); self.sql.assert_not_called()

    def test_no_client_url_token_fields_or_unsaved_document_contract(self):
        for extra in (dict(url="https://evil.invalid"), dict(token="forged"), dict(fields="anything"), dict(doc={})):
            with self.assertRaises(TypeError): health.check_phone(self.account.name, self.account.modified, **extra)
        self.http.assert_not_called()

    def test_local_health_has_no_remote_or_decryption_and_no_false_connected(self):
        result = self.view()
        self.assertEqual(result["configuration"]["token"], "configured")
        self.assertEqual(result["check"]["state"], "not_checked")
        self.assertIsNone(result["check"]["checked_at"])
        self.assertEqual(result["subscriptions"], "unknown")
        self.assertEqual(result["webhook_delivery"], "unknown")
        self.http.assert_not_called(); self.account.get_password.assert_not_called()
        for call in self.sql.call_args_list:
            selected = call.args[0].split("FROM")[0].lower()
            self.assertNotIn("payload", selected); self.assertNotIn("event_id", selected)
            self.assertNotIn("password", selected)

    def test_configuration_missing_invalid_and_unavailable_ledgers_remain_unknown(self):
        self.encrypted = []
        self.account.phone_id = None; self.account.app_id = "wrong"; self.account.version = "../v25.0"
        result = self.view(True)
        self.assertEqual(result["configuration"]["phone_id"], "missing")
        self.assertEqual(result["configuration"]["app_id"], "invalid")
        self.assertFalse(result["phone_receipts"]["available"])
        self.assertEqual(result["check"]["state"], "missing_configuration")
        self.http.assert_not_called()
        self.account.phone_id = "111001"; self.account.app_id = "333003"
        self.tables.return_value = False
        self.assertEqual(self.view()["outbox"]["reason_code"], "outbox_unavailable")

    def test_demo_inactive_missing_and_unsafe_config_block_before_transport(self):
        for field, value, expected in (("mode", "Demo", "demo_no_remote"), ("mode", None, "inactive"),
            ("status", "Inactive", "inactive"), ("phone_id", "../../escape", "missing_configuration"),
            ("version", "v25.0/escape", "missing_configuration")):
            old = self.account[field]; self.account[field] = value
            self.assertEqual(self.view(True)["check"]["state"], expected)
            self.account[field] = old
        self.http.assert_not_called(); self.account.get_password.assert_not_called()

    def test_named_token_missing_unreadable_or_header_injection_is_sanitized(self):
        for token in (None, "", " token", "secret\r\nBad: yes", "x" * 4097):
            self.account.get_password.return_value = token
            self.assertEqual(self.view(True)["check"]["state"], "missing_configuration")
        self.account.get_password.side_effect = RuntimeError("secret password failure")
        self.assertEqual(self.view(True)["check"]["state"], "missing_configuration")
        self.http.assert_not_called()

    def test_exact_fixed_phone_get_uses_bearer_and_bounded_stream_only(self):
        result = self.view(True)
        self.assertEqual(result["check"]["state"], "verified")
        self.assertEqual(result["check"]["quality_rating"], "GREEN")
        self.assertEqual(result["check"]["source"], "meta_graph_phone_get")
        self.assertFalse(result["check"]["persisted"])
        self.http.assert_called_once_with(self.account, "GET", "https://graph.facebook.com/v25.0/111001",
            params={"fields": "id,quality_rating"}, headers={"Authorization": "Bearer fictional-secret-token", "Accept": "application/json"},
            timeout=(5, 10), allow_redirects=False, stream=True)
        self.account.get_password.assert_called_once_with("token", raise_exception=False)
        self.assertTrue(self.http.return_value.closed)
        self.assertEqual(result["subscriptions"], "unknown"); self.assertEqual(result["webhook_delivery"], "unknown")

    def test_provider_check_does_not_mask_missing_webhook_configuration(self):
        self.encrypted = [("token",)]
        self.account.app_id = None
        result = self.view(True)
        self.assertEqual(result["check"]["state"], "verified")
        self.assertEqual(result["configuration"]["app_secret"], "missing")
        self.assertEqual(result["configuration"]["app_id"], "missing")
        self.assertEqual(result["webhook_delivery"], "unknown")

    def test_auth_permission_rate_limit_and_unavailable_are_distinct(self):
        for status, code, expected in ((401, None, "authentication_failed"), (403, None, "permission_denied"),
            (429, None, "rate_limited"), (400, 190, "authentication_failed"), (400, 200, "permission_denied"),
            (400, 4, "rate_limited"), (400, 130429, "rate_limited"), (400, 999, "unavailable"), (500, 190, "unavailable")):
            self.http.return_value = Response(status, {"error": {"code": code, "message": "sensitive provider body"}})
            result = self.view(True)
            self.assertEqual(result["check"]["state"], expected)
            self.assertNotIn("sensitive provider body", json.dumps(result))
            self.assertTrue(self.http.return_value.closed)

    def test_redirect_timeout_oversize_and_stream_errors_never_fake_health(self):
        responses = [Response(302), Response(headers={"Content-Type": "application/json", "Content-Length": "999999"}),
            Response(headers={"Content-Type": "text/html"}), Response(chunks=[b"x" * 8192] * 9),
            Response(chunks=[b"{", TimeoutError("sensitive stream")])]
        for response in responses:
            self.http.return_value = response
            self.assertEqual(self.view(True)["check"]["state"], "unavailable")
            self.assertTrue(response.closed)
        self.http.side_effect = TimeoutError("secret URL")
        self.assertEqual(self.view(True)["check"]["state"], "unavailable")

    def test_wrong_id_duplicate_keys_unknown_quality_and_extra_metadata_rejected(self):
        responses = [self.success(phone="999999"), self.success(quality="NEW_UNKNOWN_ENUM"),
            Response(payload={"id": "111001", "quality_rating": "GREEN", "display_phone_number": "private address"}),
            Response(chunks=[b'{"id":"bad","id":"111001","quality_rating":"GREEN"}']),
            Response(chunks=[b'{"id":"111001","quality_rating":NaN}'])]
        for response in responses:
            self.http.return_value = response
            self.assertEqual(self.view(True)["check"]["state"], "unavailable")

    def test_stream_deadline_and_close_failure_are_safe(self):
        self.http.return_value = Response(chunks=[b'{', b'"id":"111001","quality_rating":"GREEN"}'])
        with patch.object(health.time, "monotonic", side_effect=[0, 0, 10, 21]):
            self.assertEqual(self.view(True)["check"]["state"], "unavailable")
        self.assertTrue(self.http.return_value.closed)
        self.http.return_value = self.success()
        self.http.return_value.close = Mock(side_effect=RuntimeError("close"))
        self.assertEqual(self.view(True)["check"]["state"], "verified")




class TestResolveMode(unittest.TestCase):
	def resolve(self, mode, ready):
		values = {"channel_mode": mode}
		with patch.object(channel, "_setting", side_effect=values.get), \
			patch.object(channel, "api_ready", return_value=ready):
			return channel.resolve_mode()

	def test_auto_follows_the_connected_account(self):
		self.assertEqual(self.resolve("Auto", True), "api")
		self.assertEqual(self.resolve("Auto", False), "manual")

	def test_unset_mode_behaves_as_auto(self):
		self.assertEqual(self.resolve(None, True), "api")
		self.assertEqual(self.resolve(None, False), "manual")

	def test_override_wins_over_a_connected_account(self):
		self.assertEqual(self.resolve("Manual", True), "manual")
		self.assertEqual(self.resolve("Off", True), "off")

	def test_api_needs_an_active_default_account(self):
		with patch.object(channel, "_setting", return_value=None), \
			patch("frappe_whatsapp.utils.outgoing_default", return_value=None):
			self.assertFalse(channel.api_ready())
		with patch.object(channel, "_setting", return_value="Cuenta"), \
			patch.object(channel.frappe.db, "get_value", return_value="Inactive"):
			self.assertFalse(channel.api_ready())




class TestDigitsAndLinks(unittest.TestCase):
	def test_national_number_gets_the_region_code(self):
		self.assertEqual(channel.wa_digits("55 1234 5678", "MX"), "525512345678")

	def test_legacy_mobile_prefix_is_folded(self):
		self.assertEqual(channel.wa_digits("+52 1 55 1234 5678", "MX"), "525512345678")
		self.assertEqual(channel.wa_digits("5215512345678", "MX"), "525512345678")

	def test_explicit_foreign_number_is_kept(self):
		self.assertEqual(channel.wa_digits("+1 415 555 2671", "MX"), "14155552671")

	def test_unusable_numbers_return_none(self):
		for raw in (None, "", "abc", "12345"):
			self.assertIsNone(channel.wa_digits(raw, "MX"), raw)

	def test_link_encodes_the_prefill(self):
		url = channel.wa_link("525512345678", "Folio RO-1 & listo?")
		self.assertTrue(url.startswith("https://wa.me/525512345678?text="))
		self.assertEqual(unquote(url.split("text=", 1)[1]), "Folio RO-1 & listo?")
		self.assertEqual(channel.wa_link("525512345678"), "https://wa.me/525512345678")




class _Meta:
	def has_field(self, fieldname):
		return fieldname in ("display_phone_number", "print_on_tickets")




class TestDisplayNumber(unittest.TestCase):
	def test_meta_metadata_gives_the_number(self):
		self.assertEqual(channel.display_number({"display_phone_number": "+52 669 197 7032"}), "+52 669 197 7032")
		self.assertEqual(channel.display_number({"display_phone_number": "15550001111"}), "15550001111")

	def test_anything_else_is_ignored(self):
		for metadata in (None, {}, {"display_phone_number": ""}, {"display_phone_number": 52669},
				{"display_phone_number": "llámanos"}, {"display_phone_number": "+52 669 <b>1</b>"}):
			self.assertIsNone(channel.display_number(metadata), metadata)




class TestRememberDisplayNumber(unittest.TestCase):
	def setUp(self):
		self.account = frappe._dict(name="Tienda", display_phone_number="")

	def test_a_new_number_is_stored_once(self):
		with patch.object(frappe, "get_meta", return_value=_Meta()), patch.object(frappe.db, "set_value") as write:
			channel.remember_display_number(self.account, {"display_phone_number": "+52 669 197 7032"})
			channel.remember_display_number(self.account, {"display_phone_number": "+52 669 197 7032"})
		write.assert_called_once_with("WhatsApp Account", "Tienda", "display_phone_number", "+52 669 197 7032",
			update_modified=False)

	def test_no_number_no_write(self):
		with patch.object(frappe.db, "set_value") as write:
			channel.remember_display_number(self.account, {"phone_number_id": "123"})
		write.assert_not_called()




class TestTicketNumber(unittest.TestCase):
	def run_with(self, settings, account_number: str | None = "+52 1 669 197 7032"):
		def setting(fieldname):
			return settings.get(fieldname)

		with patch.object(channel, "_setting", side_effect=setting), \
				patch.object(channel, "site_region", return_value="MX"), \
				patch.object(frappe, "get_meta", return_value=_Meta()), \
				patch.object(frappe.db, "get_value", return_value=account_number):
			return channel.ticket_number()

	def test_the_connected_account_number_prints_in_international_format(self):
		self.assertEqual(self.run_with({"default_outgoing_account": "Tienda"}), "+52 669 197 7032")

	def test_the_number_the_shop_typed_wins(self):
		self.assertEqual(self.run_with({"default_outgoing_account": "Tienda", "shop_whatsapp_number": "669 111 2233"}),
			"+52 669 111 2233")

	def test_switched_off_prints_nothing(self):
		self.assertEqual(self.run_with({"default_outgoing_account": "Tienda", "print_on_tickets": 0}), "")

	def test_no_number_yet_prints_nothing(self):
		self.assertEqual(self.run_with({"default_outgoing_account": "Tienda"}, account_number=None), "")




class TestFlowRows(unittest.TestCase):
	def spec(self, *fields, screens=None):
		return {"flow_name": "Quote", "screens": screens or [{"title": "Your details", "fields": list(fields)}]}

	def test_last_screen_is_terminal_and_ids_are_letters(self):
		spec = self.spec(
			screens=[
				{"title": "One", "fields": [{"name": "a", "type": "TextInput", "label": "A"}]},
				{"title": "Empty", "fields": []},
				{"title": "Two", "fields": [{"name": "b", "type": "OptIn", "label": "B"}]},
			]
		)
		screens, fields = flow_builder._rows(spec)
		self.assertEqual([s["screen_id"] for s in screens], ["SCREEN_A", "SCREEN_B"])
		self.assertEqual([s["terminal"] for s in screens], [0, 1])
		self.assertEqual([f["screen"] for f in fields], ["SCREEN_A", "SCREEN_B"])
		self.assertEqual(flow_builder._screen_id(26), "SCREEN_AA")

	def test_long_label_is_clipped_and_kept_as_helper(self):
		label = "What is the best phone number to reach you?"
		_screens, fields = flow_builder._rows(self.spec({"name": "phone", "type": "TextInput", "label": label, "required": True}))
		self.assertLessEqual(len(fields[0]["label"]), flow_builder.LABEL_LIMITS["TextInput"])
		self.assertEqual(fields[0]["helper_text"], label)
		self.assertEqual(fields[0]["required"], 1)

	def test_dropdown_options_are_bounded(self):
		options = [{"id": f"o{i}", "title": "x" * 50} for i in range(250)]
		_screens, fields = flow_builder._rows(self.spec({"name": "pick", "type": "Dropdown", "label": "Pick", "options": options}))
		stored = json.loads(fields[0]["options"])
		self.assertEqual(len(stored), flow_builder.OPTION_LIMIT)
		self.assertTrue(all(len(o["title"]) <= flow_builder.OPTION_TITLE_LIMIT for o in stored))

	def test_invalid_specs_are_refused(self):
		for spec in (
			self.spec(),
			self.spec({"name": "x", "type": "PhotoPicker", "label": "X"}),
			self.spec({"name": "bad name", "type": "TextInput", "label": "X"}),
			self.spec({"name": "pick", "type": "Dropdown", "label": "Pick", "options": []}),
		):
			with self.assertRaises(frappe.ValidationError):
				flow_builder._rows(spec)

	def test_spec_hash_is_order_insensitive_for_keys(self):
		self.assertEqual(flow_builder.spec_hash({"a": 1, "b": [1, 2]}), flow_builder.spec_hash({"b": [1, 2], "a": 1}))
		self.assertNotEqual(flow_builder.spec_hash({"a": 1}), flow_builder.spec_hash({"a": 2}))


if __name__ == "__main__":
    unittest.main()
