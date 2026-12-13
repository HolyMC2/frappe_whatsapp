import json
import frappe
from frappe import _

MAX_IMPORT_RECIPIENTS = 5000


@frappe.whitelist()
def get_progress(name):
    """Get progress for a bulk message"""
    doc = frappe.get_doc("Bulk WhatsApp Message", name)
    doc.check_permission("read")
    return doc.get_progress()

@frappe.whitelist(methods=["POST"])
def retry_failed(name):
    """Retry failed messages"""
    doc = frappe.get_doc("Bulk WhatsApp Message", name)
    doc.check_permission("write")
    doc.retry_failed()
    return True

@frappe.whitelist(methods=["POST"])
def import_recipients(list_name, doctype, mobile_field, name_field=None, filters=None, limit=None, data_fields=None):
    """Import recipients from a DocType"""
    if filters and isinstance(filters, str):
        filters = json.loads(filters)

    if data_fields and isinstance(data_fields, str):
        data_fields = json.loads(data_fields)

    limit = _import_limit(limit)
    doc = frappe.get_doc("WhatsApp Recipient List", list_name)
    doc.check_permission("write")
    frappe.has_permission(doctype, "read", throw=True)
    count = doc.import_list_from_doctype(doctype, mobile_field, name_field, filters, limit, data_fields)
    doc.save()

    return count


def _import_limit(limit):
    """The number of records an import may read: the given limit, or the cap when none is given."""
    if isinstance(limit, bool):
        frappe.throw(_("The import limit must be a whole number from 1 to {0}.").format(MAX_IMPORT_RECIPIENTS))
    text = "" if limit is None else str(limit).strip()
    if text == "":
        return MAX_IMPORT_RECIPIENTS
    if not (text.isascii() and text.isdigit()):
        frappe.throw(_("The import limit must be a whole number from 1 to {0}.").format(MAX_IMPORT_RECIPIENTS))
    count = int(text)
    if count == 0:
        return MAX_IMPORT_RECIPIENTS
    if count > MAX_IMPORT_RECIPIENTS:
        frappe.throw(_("The import limit must be a whole number from 1 to {0}.").format(MAX_IMPORT_RECIPIENTS))
    return count
