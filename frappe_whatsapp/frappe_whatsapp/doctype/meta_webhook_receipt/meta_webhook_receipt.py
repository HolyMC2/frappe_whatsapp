"""Private inbound evidence. Only the receipt service mutates lifecycle state."""
import frappe
from frappe.model.document import Document


class MetaWebhookReceipt(Document):
    def validate(self):
        if not self.is_new():
            frappe.throw(frappe._("This WhatsApp notice cannot be edited."))


def on_doctype_update():
    # The per-minute recovery sweep reads only open receipts (Pending, Failed,
    # Processing); without this index it scans every processed receipt the site kept.
    frappe.db.add_index("Meta Webhook Receipt", ["state", "next_attempt_at"])
