import frappe
from frappe.model.document import Document

from frappe_whatsapp import identity


class WhatsAppUserID(Document):
    """What Meta's signed notices say about one customer; only `identity.learn` writes it."""

    def autoname(self):
        self.name = identity.row_name(self.business_id, self.user_id)

    def validate(self):
        if not self.flags.from_webhook:
            frappe.throw(frappe._("This WhatsApp notice cannot be edited."))
