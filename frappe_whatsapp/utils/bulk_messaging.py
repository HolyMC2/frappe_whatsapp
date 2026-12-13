import json
import frappe
from frappe.utils import cint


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
        
    doc = frappe.get_doc("WhatsApp Recipient List", list_name)
    doc.check_permission("write")
    frappe.has_permission(doctype, "read", throw=True)
    count = doc.import_list_from_doctype(doctype, mobile_field, name_field, filters, limit, data_fields)
    doc.save()
    
    return count

def schedule_bulk_messages():
    """Close every queued bulk message whose recipients have all been processed."""
    bulk_messages = frappe.get_all(
        "Bulk WhatsApp Message", 
        filters={
            "status": "Queued",
            "docstatus": 1
        },
        fields=["name", "recipient_count", "sent_count"]
    )
    
    for bulk in bulk_messages:
        if cint(bulk.sent_count) < cint(bulk.recipient_count):
            continue

        failed_count = frappe.db.count("WhatsApp Message", {
            "bulk_message_reference": bulk.name,
            "status": "Failed"
        })
        status = "Partially Failed" if failed_count else "Completed"
        frappe.db.set_value("Bulk WhatsApp Message", bulk.name, "status", status)
