"""Tie each customer's phone number to their WhatsApp user id from the notices this site already keeps."""

# A customer who hides their number from now on writes under the id alone: this is what puts that
# message in the chat they already have.

import frappe

from frappe_whatsapp import identity

BATCH = 2000
_MESSAGE = "$.change.value.messages[0]"
_STATUS = "$.change.value.statuses[0]"


def execute():
    if not frappe.db.table_exists("Meta Webhook Receipt") or not identity.ready():
        return
    last = ""
    while True:
        rows = frappe.db.sql(
            f"""SELECT name, event_type,
                JSON_UNQUOTE(JSON_EXTRACT(payload, '$.business_id')) AS business_id,
                JSON_UNQUOTE(JSON_EXTRACT(payload, '{_MESSAGE}.from')) AS sender,
                JSON_UNQUOTE(JSON_EXTRACT(payload, '{_MESSAGE}.from_user_id')) AS sender_id,
                JSON_UNQUOTE(JSON_EXTRACT(payload, '$.change.value.contacts[0].profile.name')) AS profile_name,
                JSON_UNQUOTE(JSON_EXTRACT(payload, '{_STATUS}.recipient_type')) AS recipient_type,
                JSON_UNQUOTE(JSON_EXTRACT(payload, '{_STATUS}.recipient_id')) AS recipient,
                JSON_UNQUOTE(JSON_EXTRACT(payload, '{_STATUS}.recipient_user_id')) AS recipient_id
            FROM `tabMeta Webhook Receipt`
            WHERE provider='WhatsApp' AND event_type IN ('message', 'status') AND name > %s
            ORDER BY name LIMIT {BATCH}""",
            (last,),
            as_dict=True,
        )
        for row in rows:
            _remember(row)
        if len(rows) < BATCH:
            return
        last = rows[-1].name


def _remember(row):
    phone, user_id = (row.sender, row.sender_id) if row.event_type == "message" else (row.recipient, row.recipient_id)
    if row.recipient_type == "group" or not row.business_id or not identity.is_phone(phone) or not identity.is_user_id(user_id):
        return
    name = row.profile_name if row.event_type == "message" and row.profile_name != "null" else ""
    identity.learn(row.business_id, user_id, phone=phone, profile_name=name)
