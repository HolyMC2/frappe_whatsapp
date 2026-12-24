"""Who a WhatsApp customer is when Meta gives their id for this business (BSUID) and maybe no phone number."""

# A user id is never a phone number: it goes in `wa_user_id`, never in `from`, `to` or any field that is
# dialled, printed or matched by its digits.
# https://developers.facebook.com/documentation/business-messaging/whatsapp/business-scoped-user-ids

from __future__ import annotations

import hashlib
import json
import re

import frappe

DOCTYPE = "WhatsApp User ID"
MESSAGE = "WhatsApp Message"
# Apps hear that a customer known only by their id now has a number: {business_id, accounts, user_id, phone, profile_name}.
NUMBER_KNOWN_HOOK = "whatsapp_number_known"
_USER_ID = re.compile(r"[A-Z]{2}\.(?:ENT\.)?[A-Za-z0-9]{1,128}")
_PHONE = re.compile(r"[0-9]{1,20}")


def is_user_id(value) -> bool:
    return isinstance(value, str) and _USER_ID.fullmatch(value) is not None


def is_phone(value) -> bool:
    return isinstance(value, str) and _PHONE.fullmatch(value) is not None


def digits(value) -> str:
    """The digits of a phone number; none for a user id, whose digits are nobody's phone."""
    return "" if is_user_id(value) else re.sub(r"[^0-9]", "", str(value or ""))


def address(peer: str) -> dict:
    """How a Graph request names its recipient: a number in `to`, a user id in `recipient`."""
    return {"recipient": peer} if is_user_id(peer) else {"to": peer}


def recipient_of(payload: dict):
    """The one recipient a Graph request names (Meta reads `to` first when both are there)."""
    return payload.get("to") or payload.get("recipient")


def sender(message: dict) -> frappe._dict:
    """{phone, user_id, parent_user_id, peer} of an inbound message; `peer` is what identifies them in this notice, None when nothing valid does."""
    phone, user_id = message.get("from"), message.get("from_user_id")
    known = user_id if is_user_id(user_id) else ""
    if not phone:
        return frappe._dict(phone="", user_id=known, parent_user_id=message.get("from_parent_user_id"), peer=known or None)
    return frappe._dict(phone=phone, user_id=known, parent_user_id=message.get("from_parent_user_id"),
                        peer=phone if is_phone(phone) else None)


def contact_of(contacts, who) -> dict:
    """The `contacts` entry that describes this sender."""
    for contact in contacts or []:
        if (who.phone and contact.get("wa_id") == who.phone) or (who.user_id and contact.get("user_id") == who.user_id):
            return contact
    return {}


def display_name(contact: dict) -> str | None:
    profile = contact.get("profile") or {}
    username = profile.get("username")
    return profile.get("name") or (f"@{username}" if username else None)


def shared_number(message: dict) -> str:
    """The sender's own number, given through WhatsApp's «share my number» button."""
    # Any other card (`origin` «other») can be somebody else's, so it never says who the sender is.
    cards = message.get("contacts")
    if message.get("type") != "contacts" or not isinstance(cards, list) or len(cards) != 1 or not isinstance(cards[0], dict):
        return ""
    phones = cards[0].get("phones")
    if cards[0].get("origin") != "contact_request" or not isinstance(phones, list) or len(phones) != 1:
        return ""
    number = phones[0].get("wa_id") if isinstance(phones[0], dict) else None
    return number if is_phone(number) and len(number) >= 8 else ""


def cards_text(message: dict) -> str:
    """A shared contact card as the chat shows it: a line per person, their name and numbers."""
    lines = []
    for card in message.get("contacts") or []:
        if not isinstance(card, dict):
            continue
        name = card.get("name") if isinstance(card.get("name"), dict) else {}
        numbers = [str(row.get("phone") or row.get("wa_id")) for row in card.get("phones") or []
                   if isinstance(row, dict) and (row.get("phone") or row.get("wa_id"))]
        line = " · ".join(part for part in (name.get("formatted_name"), *numbers) if part)
        if line:
            lines.append(line)
    return "\n".join(lines)


def ready() -> bool:
    return bool(frappe.db.table_exists(DOCTYPE) and frappe.db.has_column(MESSAGE, "wa_user_id"))


def row_name(business_id: str, user_id: str) -> str:
    return hashlib.sha256(json.dumps([business_id, user_id]).encode()).hexdigest()[:40]


def _row(name, for_update=False):
    return frappe.db.get_value(DOCTYPE, name, ["name", "phone", "username", "profile_name", "parent_user_id", "replaces"],
                               as_dict=True, for_update=for_update)


def learn(business_id: str, user_id: str, *, phone="", username="", profile_name="", parent_user_id="", replaces="") -> frappe._dict:
    """Keep what a signed notice says about this customer. {phone, number_is_new}: `number_is_new` when they were known only by their id."""
    said = {"phone": phone, "username": username, "profile_name": profile_name, "parent_user_id": parent_user_id, "replaces": replaces}
    said = {field: str(value)[:140] for field, value in said.items() if value}
    name = row_name(business_id, user_id)
    row = _row(name)
    if not row:
        point = "wa_user_id_" + frappe.generate_hash(length=10)
        frappe.db.savepoint(point)
        try:
            doc = frappe.get_doc({"doctype": DOCTYPE, "business_id": business_id, "user_id": user_id, **said})
            doc.flags.from_webhook = True
            doc.insert(ignore_permissions=True)
            _only_holder(business_id, user_id, phone)
            return frappe._dict(phone=phone, number_is_new=False)
        except (frappe.DuplicateEntryError, frappe.UniqueValidationError):
            frappe.db.rollback(save_point=point)
            row = _row(name, for_update=True)
            if not row:
                raise
    changed = {field: value for field, value in said.items() if (row.get(field) or "") != value}
    if changed:
        frappe.db.set_value(DOCTYPE, name, changed)
        _only_holder(business_id, user_id, changed.get("phone"))
    return frappe._dict(phone=phone or row.phone or "", number_is_new=bool(phone and not row.phone))


def _only_holder(business_id: str, user_id: str, phone: str | None) -> None:
    """A number is one person's at a time: whoever had it before (a line the company gave to somebody else) keeps their chat and loses the number."""
    if phone:
        frappe.db.sql(
            "UPDATE `tabWhatsApp User ID` SET phone=NULL WHERE business_id=%s AND phone=%s AND user_id<>%s",
            (business_id, phone, user_id))


def number_known(business_id: str, user_id: str, phone: str, profile_name=None) -> None:
    """The customer's number arrived: their earlier messages take it, so one chat goes on, and the apps hear it."""
    accounts = _accounts(business_id)
    if not accounts:
        return
    for direction, field in (("Incoming", "from"), ("Outgoing", "to")):
        frappe.db.sql(
            f"""UPDATE `tabWhatsApp Message` SET `{field}`=%(phone)s
            WHERE wa_user_id=%(user_id)s AND type=%(direction)s AND whatsapp_account IN %(accounts)s
            AND COALESCE(`{field}`, '')=''""",
            {"phone": phone, "user_id": user_id, "direction": direction, "accounts": tuple(accounts)},
        )
    event = {"business_id": business_id, "accounts": accounts, "user_id": user_id, "phone": phone, "profile_name": profile_name}
    for handler in frappe.get_hooks(NUMBER_KNOWN_HOOK) or []:
        point = "wa_number_" + frappe.generate_hash(length=10)
        frappe.db.savepoint(point)
        try:
            frappe.get_attr(handler)(event)
        except frappe.QueryDeadlockError:
            raise  # the transaction is gone: the receipt starts again
        except Exception:
            # What an app does with the number must not cost the message that brought it.
            frappe.db.rollback(save_point=point)
            frappe.log_error(title="WhatsApp number not taken by an app", message=f"{handler}\n{frappe.get_traceback()}")


def _accounts(business_id: str) -> list:
    return frappe.get_all("WhatsApp Account", filters={"business_id": business_id}, pluck="name")


def phone_of(business_id, user_id) -> str:
    """The number Meta has reported for this customer, or «»."""
    if not business_id or not is_user_id(user_id) or not ready():
        return ""
    return frappe.db.get_value(DOCTYPE, row_name(business_id, user_id), "phone") or ""


def user_ids_of(business_id, phones) -> list[str]:
    """The ids of the customer with any of these exact numbers, newest first."""
    phones = [phone for phone in phones if is_phone(phone)]
    if not business_id or not phones or not ready():
        return []
    return frappe.get_all(DOCTYPE, filters={"business_id": business_id, "phone": ["in", phones]}, pluck="user_id",
                          order_by="creation desc", limit=5)


def earlier_ids(business_id, user_id, limit=5) -> list[str]:
    """The ids this customer had before changing their number, newest first."""
    found = []
    while user_id and len(found) < limit and ready():
        user_id = frappe.db.get_value(DOCTYPE, row_name(business_id, user_id), "replaces")
        if not user_id or user_id in found:
            break
        found.append(user_id)
    return found


def business_of(account_id: str):
    """The WhatsApp Business Account of one business number (Meta's phone_number_id)."""
    return frappe.db.get_value("WhatsApp Account", {"phone_id": account_id}, "business_id")


def learn_from_change(business_id: str, value: dict) -> frappe._dict | None:
    """{user_id, phone, number_is_new, profile_name} of the customer of one atomic `messages` notice, or None when it names no user id."""
    if value.get("messages"):
        message = value["messages"][0]
        if message.get("type") == "system":
            return _renumbered(business_id, message.get("system"))
        who = sender(message)
        contact = contact_of(value.get("contacts"), who)
        said = {"phone": who.phone if is_phone(who.phone) else shared_number(message),
                "username": (contact.get("profile") or {}).get("username"),
                "profile_name": (contact.get("profile") or {}).get("name"),
                "parent_user_id": who.parent_user_id}
        user_id = who.user_id
    elif value.get("statuses"):
        entry = value["statuses"][0]
        if entry.get("recipient_type") == "group" or not is_user_id(entry.get("recipient_user_id")):
            return None
        user_id = entry["recipient_user_id"]
        said = {"phone": entry.get("recipient_id") if is_phone(entry.get("recipient_id")) else "",
                "parent_user_id": entry.get("recipient_parent_user_id")}
    else:
        return None
    if not user_id or not ready():
        return None
    seen = learn(business_id, user_id, **said)
    return seen.update(user_id=user_id, profile_name=said.get("profile_name"))


def _renumbered(business_id: str, system) -> frappe._dict | None:
    """The customer changed their phone number, which also gives them a new id."""
    if not isinstance(system, dict) or not is_user_id(system.get("user_id")) or not ready():
        return None
    before = system.get("previous_user_id")
    phone = system.get("wa_id") if is_phone(system.get("wa_id")) else ""
    earlier = _row(row_name(business_id, before)) if is_user_id(before) else None
    seen = learn(
        business_id, system["user_id"], phone=phone, parent_user_id=system.get("parent_user_id"),
        username=earlier and earlier.username, profile_name=earlier and earlier.profile_name,
        replaces=before if is_user_id(before) and before != system["user_id"] else "",
    )
    return seen.update(user_id=system["user_id"], profile_name=earlier and earlier.profile_name)
