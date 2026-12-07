"""Read-only health boundary: provider doubles and rollback-only SQL evidence.

Merged here: test_channel.py.
- test_channel: One site-wide WhatsApp channel: API when connected, wa.me otherwise, never both.
"""

# Copyright (c) 2025, Shridhar Patil and Contributors
# See license.txt

import frappe
from frappe_whatsapp.testing import IntegrationTestCase
# Copyright (c) 2022, Shridhar Patil and Contributors
# See license.txt

# Copyright (c) 2025, Shridhar Patil and Contributors
# See license.txt

import json

import unittest
import uuid
from unittest.mock import Mock, patch

from frappe_whatsapp import account_health as health
from frappe_whatsapp.frappe_whatsapp.tests.fakes import Response
from urllib.parse import unquote

from frappe_whatsapp import channel
from frappe_whatsapp.patches import unify_channel_mode




class TestWhatsAppAccount(IntegrationTestCase):
    """Tests for WhatsApp Account doctype."""

    def setUp(self):
        # Clean up any existing test accounts
        for name in frappe.get_all("WhatsApp Account", filters={"account_name": ["like", "Test WA Account%"]}, pluck="name"):
            frappe.delete_doc("WhatsApp Account", name, force=True)
        # Clear ALL defaults to prevent cascading on_update side effects
        # (other test classes' accounts would trigger there_must_be_only_one_default)
        frappe.db.sql("UPDATE `tabWhatsApp Account` SET is_default_incoming=0, is_default_outgoing=0")
        frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

    def tearDown(self):
        for name in frappe.get_all("WhatsApp Account", filters={"account_name": ["like", "Test WA Account%"]}, pluck="name"):
            frappe.delete_doc("WhatsApp Account", name, force=True)
        frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

    def _make_account(self, account_name="Test WA Account 1", **kwargs):
        """Helper to create a WhatsApp Account."""
        doc = frappe.get_doc({
            "doctype": "WhatsApp Account",
            "token": "test-token",
            "account_name": account_name,
            "status": kwargs.get("status", "Active"),
            "url": kwargs.get("url", "https://graph.facebook.com"),
            "version": kwargs.get("version", "v17.0"),
            "phone_id": kwargs.get("phone_id", f"phone_{account_name.replace(' ', '_')}"),
            "business_id": kwargs.get("business_id", "test_business_id"),
            "app_id": kwargs.get("app_id", "test_app_id"),
            "webhook_verify_token": kwargs.get("webhook_verify_token", f"verify_{account_name.replace(' ', '_')}"),
            "is_default_incoming": kwargs.get("is_default_incoming", 0),
            "is_default_outgoing": kwargs.get("is_default_outgoing", 0),
        })
        doc.insert(ignore_permissions=True)
        if kwargs.get("token"):
            from frappe.utils.password import set_encrypted_password
            set_encrypted_password("WhatsApp Account", doc.name, kwargs["token"], "token")
        return doc

    def test_account_creation(self):
        """Test basic account creation."""
        doc = self._make_account()
        self.assertTrue(frappe.db.exists("WhatsApp Account", doc.name))
        self.assertEqual(doc.status, "Active")
        self.assertEqual(doc.url, "https://graph.facebook.com")

    def test_account_autoname(self):
        """Test account is named from account_name field."""
        doc = self._make_account(account_name="Test WA Account Autoname")
        self.assertEqual(doc.name, "Test WA Account Autoname")

    def test_unique_phone_id(self):
        """Test phone_id must be unique."""
        self._make_account(account_name="Test WA Account Unique1", phone_id="unique_phone_id")
        with self.assertRaises(frappe.UniqueValidationError):
            self._make_account(account_name="Test WA Account Unique2", phone_id="unique_phone_id")

    def test_unique_webhook_verify_token(self):
        """Test webhook_verify_token must be unique."""
        self._make_account(account_name="Test WA Account Token1", webhook_verify_token="same_token")
        with self.assertRaises(frappe.UniqueValidationError):
            self._make_account(account_name="Test WA Account Token2", webhook_verify_token="same_token")

    def test_only_one_default_incoming(self):
        """Test only one account can be default incoming."""
        doc1 = self._make_account(
            account_name="Test WA Account Default1",
            is_default_incoming=1,
            phone_id="default_phone_1",
            webhook_verify_token="default_verify_1"  # gitleaks:allow (fictional test token)
        )
        doc2 = self._make_account(
            account_name="Test WA Account Default2",
            is_default_incoming=1,
            phone_id="default_phone_2",
            webhook_verify_token="default_verify_2"  # gitleaks:allow (fictional test token)
        )

        # After doc2 is set as default, doc1 should no longer be default
        doc1.reload()
        self.assertEqual(doc1.is_default_incoming, 0)
        self.assertEqual(doc2.is_default_incoming, 1)

    def test_only_one_default_outgoing(self):
        """Test only one account can be default outgoing."""
        doc1 = self._make_account(
            account_name="Test WA Account Out1",
            is_default_outgoing=1,
            phone_id="out_phone_1",
            webhook_verify_token="out_verify_1"
        )
        doc2 = self._make_account(
            account_name="Test WA Account Out2",
            is_default_outgoing=1,
            phone_id="out_phone_2",
            webhook_verify_token="out_verify_2"
        )

        doc1.reload()
        self.assertEqual(doc1.is_default_outgoing, 0)
        self.assertEqual(doc2.is_default_outgoing, 1)

    def test_setting_non_default_does_not_affect_others(self):
        """Test setting an account as non-default doesn't change others."""
        doc1 = self._make_account(
            account_name="Test WA Account Keep1",
            is_default_incoming=1,
            phone_id="keep_phone_1",
            webhook_verify_token="keep_verify_1"
        )
        doc2 = self._make_account(
            account_name="Test WA Account Keep2",
            is_default_incoming=0,
            phone_id="keep_phone_2",
            webhook_verify_token="keep_verify_2"
        )

        doc1.reload()
        self.assertEqual(doc1.is_default_incoming, 1)
        self.assertEqual(doc2.is_default_incoming, 0)

    def test_both_defaults_on_same_account(self):
        """Test same account can be both default incoming and outgoing."""
        doc = self._make_account(
            account_name="Test WA Account Both",
            is_default_incoming=1,
            is_default_outgoing=1,
        )
        doc.reload()
        self.assertEqual(doc.is_default_incoming, 1)
        self.assertEqual(doc.is_default_outgoing, 1)




class TestWhatsAppSettings(IntegrationTestCase):
    """Tests for WhatsApp Settings doctype."""

    def test_settings_exists(self):
        """Test WhatsApp Settings singleton exists."""
        settings = frappe.get_single("WhatsApp Settings")
        self.assertIsNotNone(settings)

    def test_settings_is_single(self):
        """Test that WhatsApp Settings is a Single doctype."""
        meta = frappe.get_meta("WhatsApp Settings")
        self.assertTrue(meta.issingle)




class TestWhatsAppProfiles(IntegrationTestCase):
    """Tests for WhatsApp Profiles doctype."""

    def setUp(self):
        # Clean up leftover profiles from other test classes (e.g., notification tests)
        for name in frappe.get_all("WhatsApp Profiles", filters={"number": ["like", "9199%"]}, pluck="name"):
            frappe.delete_doc("WhatsApp Profiles", name, force=True)
        frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

    def tearDown(self):
        for name in frappe.get_all("WhatsApp Profiles", filters={"number": ["like", "9199%"]}, pluck="name"):
            frappe.delete_doc("WhatsApp Profiles", name, force=True)
        frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

    def _make_profile(self, **kwargs):
        """Helper to create a WhatsApp Profile."""
        doc = frappe.get_doc({
            "doctype": "WhatsApp Profiles",
            "profile_name": kwargs.get("profile_name", "Test User"),
            "number": kwargs.get("number", "919900112233"),
            "whatsapp_account": kwargs.get("whatsapp_account", ""),
        })
        doc.insert(ignore_permissions=True)
        return doc

    def test_profile_creation(self):
        """Test basic profile creation."""
        doc = self._make_profile()
        self.assertTrue(frappe.db.exists("WhatsApp Profiles", doc.name))

    def test_format_whatsapp_number_strips_plus(self):
        """Test that leading + is stripped from number."""
        doc = self._make_profile(number="+919900112299")
        self.assertEqual(doc.number, "919900112299")

    def test_number_without_plus_unchanged(self):
        """Test that number without + is unchanged."""
        doc = self._make_profile(number="919900112234")
        self.assertEqual(doc.number, "919900112234")

    def test_set_title_with_name_and_number(self):
        """Test title is set to 'profile_name - number'."""
        doc = self._make_profile(profile_name="John Doe", number="919900112235")
        self.assertEqual(doc.title, "John Doe - 919900112235")

    def test_set_title_with_only_number(self):
        """Test title when only number is present."""
        doc = self._make_profile(profile_name="", number="919900112236")
        self.assertEqual(doc.title, "919900112236")

    def test_set_title_with_only_profile_name(self):
        """Test title when only profile_name is present (but number is required)."""
        doc = self._make_profile(profile_name="Jane Doe", number="919900112237")
        self.assertEqual(doc.title, "Jane Doe - 919900112237")

    def test_unique_number(self):
        """Test number field is unique."""
        self._make_profile(number="919900112238")
        with self.assertRaises(frappe.UniqueValidationError):
            self._make_profile(number="919900112238")




class TestWhatsAppRecipientList(IntegrationTestCase):
    """Tests for WhatsApp Recipient List doctype."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._ensure_test_user_with_mobile()

    @classmethod
    def _ensure_test_user_with_mobile(cls):
        """Ensure there's at least one user with mobile_no set for import tests."""
        if not frappe.db.get_value("User", "Administrator", "mobile_no"):
            frappe.db.set_value("User", "Administrator", "mobile_no", "919900000001")
            frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

    def tearDown(self):
        for name in frappe.get_all("WhatsApp Recipient List", filters={"list_name": ["like", "Test Recipient%"]}, pluck="name"):
            frappe.delete_doc("WhatsApp Recipient List", name, force=True)
        frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries

    def _make_recipient_list(self, list_name="Test Recipient List 1", recipients=None):
        """Helper to create a WhatsApp Recipient List."""
        doc = frappe.get_doc({
            "doctype": "WhatsApp Recipient List",
            "list_name": list_name,
            "description": "Test list",
        })
        if recipients:
            for r in recipients:
                doc.append("recipients", r)
        doc.insert(ignore_permissions=True)
        return doc

    def test_recipient_list_creation(self):
        """Test basic recipient list creation."""
        doc = self._make_recipient_list(recipients=[
            {"mobile_number": "919900112233", "recipient_name": "User 1"},
        ])
        self.assertTrue(frappe.db.exists("WhatsApp Recipient List", doc.name))

    def test_recipient_list_autoname(self):
        """Test list is named from list_name field."""
        doc = self._make_recipient_list(
            list_name="Test Recipient Autoname",
            recipients=[{"mobile_number": "919900112233"}]
        )
        self.assertEqual(doc.name, "Test Recipient Autoname")

    def test_validate_requires_recipients_on_existing(self):
        """Test validation requires at least one recipient on existing docs."""
        doc = self._make_recipient_list(
            list_name="Test Recipient Validate",
            recipients=[{"mobile_number": "919900112233"}]
        )
        # Remove all recipients and try to save
        doc.recipients = []
        with self.assertRaises(frappe.ValidationError):
            doc.save()

    def test_import_list_from_doctype(self):
        """Test importing recipients from another doctype (User)."""
        doc = self._make_recipient_list(
            list_name="Test Recipient Import",
            recipients=[{"mobile_number": "placeholder"}]
        )

        count = doc.import_list_from_doctype(
            doctype="User",
            mobile_field="mobile_no",
            name_field="full_name",
            filters={"mobile_no": ["is", "set"]},
            limit=5,
        )

        self.assertGreater(count, 0)
        doc.save()

    def test_import_list_with_data_fields(self):
        """Test importing with additional data fields."""
        doc = self._make_recipient_list(
            list_name="Test Recipient DataFields",
            recipients=[{"mobile_number": "placeholder"}]
        )

        count = doc.import_list_from_doctype(
            doctype="User",
            mobile_field="mobile_no",
            name_field="full_name",
            data_fields=["email", "first_name"],
            filters={"mobile_no": ["is", "set"]},
            limit=5,
        )

        self.assertGreater(count, 0)
        doc.save()
        # Verify recipient_data contains the data fields
        for recipient in doc.recipients:
            if recipient.recipient_data:
                data = json.loads(recipient.recipient_data)
                self.assertIsInstance(data, dict)

    def test_import_list_with_default_field_name(self):
        """Test importing with 'name' (a framework default_field) in data_fields."""
        doc = self._make_recipient_list(
            list_name="Test Recipient DefaultField",
            recipients=[{"mobile_number": "placeholder"}]
        )

        count = doc.import_list_from_doctype(
            doctype="User",
            mobile_field="mobile_no",
            name_field="full_name",
            data_fields=["name"],
            filters={"mobile_no": ["is", "set"]},
            limit=3,
        )

        self.assertGreater(count, 0)
        doc.save()
        for recipient in doc.recipients:
            data = json.loads(recipient.recipient_data)
            self.assertIn("name", data)
            self.assertTrue(data["name"])
            self.assertTrue(frappe.db.exists("User", data["name"]))

    def test_import_clears_existing_recipients(self):
        """Test that import replaces existing recipients."""
        doc = self._make_recipient_list(
            list_name="Test Recipient Clear",
            recipients=[
                {"mobile_number": "919900112233", "recipient_name": "Old User"},
            ]
        )
        self.assertEqual(len(doc.recipients), 1)

        doc.import_list_from_doctype(
            doctype="User",
            mobile_field="mobile_no",
            filters={"mobile_no": ["is", "set"]},
            limit=5,
        )
        # Old recipients should be cleared
        for r in doc.recipients:
            self.assertNotEqual(r.recipient_name, "Old User")

    def test_import_formats_mobile_number(self):
        """Test that imported mobile numbers strip non-numeric characters."""
        doc = self._make_recipient_list(
            list_name="Test Recipient Format",
            recipients=[{"mobile_number": "placeholder"}]
        )

        # The import function strips non-numeric characters except +
        doc.recipients = []
        doc.append("recipients", {
            "mobile_number": "+91-9900-112233",
            "recipient_name": "Format Test",
        })
        # Manual mobile number isn't auto-formatted (that's in import logic)
        # Test the import logic separately by checking the function
        mobile = "+91-9900-112233"
        formatted = ''.join(char for char in mobile if char.isdigit() or char == '+')
        self.assertEqual(formatted, "+919900112233")




class TestAccountHealthSQL(unittest.TestCase):
    def setUp(self):
        self.point = "health_" + frappe.generate_hash(length=10)
        frappe.db.savepoint(self.point)
        self.addCleanup(lambda: frappe.db.rollback(save_point=self.point))
        self.enterContext(patch.object(frappe, "session", frappe._dict(user="Administrator")))
        self.http = self.enterContext(patch.object(health.transport, "raw"))
        self.suffix = str(uuid.uuid4().int)[:24]
        self.phone, self.waba, self.app = self.suffix + "1", self.suffix + "2", self.suffix + "3"
        self.account = frappe.get_doc({"doctype": "WhatsApp Account", "account_name": "health-fixture-" + self.suffix,
            "phone_id": self.phone, "business_id": self.waba, "app_id": self.app, "mode": "Demo", "status": "Inactive", "version": "v25.0"}).insert(ignore_permissions=True)

    def receipt(self, account_id, *, app_id=None, provider="WhatsApp", kind="message", state="Pending"):
        from frappe_whatsapp.webhook_receipts import _prepare
        values = _prepare({"provider": provider, "account_id": account_id, "app_id": app_id or self.app,
            "event_type": kind, "event_id": frappe.generate_hash(length=20), "payload": {"private": "do not return message contents"}})
        values["state"] = state
        doc = frappe.get_doc(values); doc.name = values["event_key"]; doc.db_insert()

    def test_exact_phone_app_counts_and_bounded_waba_observations_without_payload(self):
        self.receipt(self.phone)
        self.receipt(self.phone, state="Failed")
        self.receipt(self.phone, app_id=self.app + "4", state="Failed")
        self.receipt(self.phone, provider="Messenger", state="Failed")
        self.receipt(self.phone + "9", state="Failed")
        for _ in range(12): self.receipt(self.waba, kind="phone_number_quality_update", state="Ignored")
        self.receipt(self.waba, kind="message_template_status_update", app_id=self.app + "4")
        result = health.get_health(self.account.name, str(self.account.modified))
        self.assertEqual(result["phone_receipts"]["total"], 2)
        self.assertEqual(result["phone_receipts"]["backlog"], 1)
        self.assertEqual(result["phone_receipts"]["failed"], 1)
        self.assertEqual(result["waba_receipts"]["total"], 12)
        self.assertEqual(len(result["waba_observations"]), 10)
        self.assertTrue(all(row["phone_mapping"] == "unverified" and row["interpretation"] == "unsupported_order_unverified" for row in result["waba_observations"]))
        self.assertNotIn("do not return message contents", json.dumps(result))
        self.assertEqual(result["check"]["state"], "not_checked")
        self.http.assert_not_called()

    def test_real_modified_guard_rejects_stale_browser_and_demo_never_calls_provider(self):
        with self.assertRaises(frappe.ValidationError): health.check_phone(self.account.name, "2000-01-01 00:00:00")
        result = health.check_phone(self.account.name, str(self.account.modified))
        self.assertEqual(result["check"]["state"], "demo_no_remote")
        self.http.assert_not_called()

    def test_outbox_unknown_count_has_exact_phone_provider_scope(self):
        for account_id, provider, state in ((self.phone, "WhatsApp", "Unknown"), (self.phone, "WhatsApp", "Failed"),
            (self.phone, "Messenger", "Unknown"), (self.phone + "8", "WhatsApp", "Unknown")):
            frappe.get_doc({"doctype": "CRM Outbound Intent", "name": uuid.uuid4().hex * 2,
                "provider": provider, "account_id": account_id, "state": state}).db_insert()
        result = health.get_health(self.account.name, str(self.account.modified))
        self.assertEqual(result["outbox"]["unknown"], 1)
        self.assertEqual(result["outbox"]["failed"], 1)
        self.assertEqual(result["outbox"]["backlog"], 0)
        self.http.assert_not_called()

    def test_real_role_revocation_beats_cached_manager_role(self):
        user = "health-" + self.suffix + "@example.invalid"
        doc = frappe.get_doc({"doctype": "User", "name": user, "email": user, "first_name": "Health fixture", "enabled": 1})
        doc.db_insert()
        role = frappe.get_doc({"doctype": "Has Role", "parent": user, "parenttype": "User", "parentfield": "roles", "role": "System Manager"})
        role.db_insert()
        frappe.session.user = user
        health._manager()
        frappe.db.delete("Has Role", {"name": role.name})
        with patch.object(frappe, "get_roles", return_value=["System Manager"]):
            with self.assertRaises(frappe.PermissionError): health.get_health(self.account.name, str(self.account.modified))
        self.http.assert_not_called()




class TestUnifyPatch(unittest.TestCase):
	def run_patch(self, stored):
		writes = {}
		with patch.object(unify_channel_mode, "_single", side_effect=lambda dt, f: stored.get((dt, f))), \
			patch.object(unify_channel_mode.frappe.db, "set_single_value", side_effect=lambda dt, f, v: writes.__setitem__(f, v)):
			unify_channel_mode.execute()
		return writes

	def test_marketing_deeplink_becomes_manual_with_the_shop_phone(self):
		writes = self.run_patch({("Marketing Settings", "channel_tier"): "shop_session",
			("Marketing Settings", "channel_shop_phone"): "+52 55 0000 0000"})
		self.assertEqual(writes, {"channel_mode": "Manual", "shop_whatsapp_number": "+52 55 0000 0000"})

	def test_stricter_choice_wins(self):
		writes = self.run_patch({("Marketing Settings", "channel_tier"): "waba",
			("Taller App Settings", "whatsapp_mode"): "Off"})
		self.assertEqual(writes["channel_mode"], "Off")

	def test_nothing_stored_means_auto(self):
		self.assertEqual(self.run_patch({}), {"channel_mode": "Auto"})
