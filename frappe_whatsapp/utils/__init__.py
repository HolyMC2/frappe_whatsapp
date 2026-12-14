"""Run on each event."""
import frappe

from frappe.core.doctype.server_script.server_script_utils import EVENT_MAP


def run_server_script_for_doc_event(doc, event):
    """Run on each event."""
    if event not in EVENT_MAP:
        return

    if frappe.flags.in_install:
        return

    if frappe.flags.in_migrate:
        return
    
    if frappe.flags.in_uninstall:
        return

    # A Data Import run with «Don't Send Emails» sends no notices either, as
    # Frappe's own Notification skips imports: one template message per
    # imported row would reach every customer in the sheet.
    if frappe.flags.in_import and frappe.flags.mute_emails:
        return

    notification = get_notifications_map().get(
        doc.doctype, {}
    ).get(EVENT_MAP[event], None)

    if notification:
        # run all scripts for this doctype + event
        for notification_name in notification:
            _schedule_whatsapp_notification(notification_name, doc)


def _schedule_whatsapp_notification(notification_name, doc):
    """Schedule WhatsApp notification to run after commit.

    Frappe v16 disallows frappe.db.commit() in doc hooks, so we defer
    the API call to after the transaction commits. This ensures share
    keys (for document print attachments) are persisted before the
    WhatsApp message containing their URL is sent to Meta.

    On Frappe v14/v15, after_commit is not available, so we call directly.
    """
    if hasattr(frappe.db, "after_commit"):
        # Frappe v16+: run after the doc-event transaction commits so that
        # share keys / set-property-after-alert writes are visible to Meta,
        # and commit our own writes (WhatsApp Message + Notification Log)
        # since we are outside the request's auto-commit scope.
        frappe.db.after_commit.add(
            lambda: _send_whatsapp_notification(
                notification_name, doc.doctype, doc.name, commit=True
            )
        )
    else:
        # Frappe v14/v15
        _send_whatsapp_notification(notification_name, doc.doctype, doc.name)


def _send_whatsapp_notification(notification_name, doctype, docname, commit=False):
    """Send WhatsApp notification."""
    try:
        doc = frappe.get_doc(doctype, docname)
        frappe.get_doc(
            "WhatsApp Notification",
            notification_name
        ).send_template_message(doc)
        if commit:
            # nosemgrep: frappe-manual-commit -- runs in after_commit callback outside request scope; WhatsApp Message + Notification Log rows rely on this to persist
            frappe.db.commit()
    except Exception:
        if commit:
            frappe.db.rollback()
        frappe.log_error(
            title=f"WhatsApp Notification failed: {notification_name}"
        )


NOTIFICATION_MAP_KEY = "whatsapp_notification_map"
# Enabled notifications by scheduler frequency, plus the «Days Before/After» ones the
# daily job reads. Every scheduler tick asks it, so a site without such notifications
# answers from Redis. Saved, deleted and migrated notifications clear it at once; the
# expiry only bounds a raw database write that skipped the document.
SCHEDULE_KEY = "whatsapp_notification_schedule"
SCHEDULE_TTL = 600
DAYS_EVENTS = ("Days Before", "Days After")


def clear_notification_cache(*args, **kwargs):
    """Forget both cached notification views (document events, schedule)."""
    frappe.cache().delete_value(NOTIFICATION_MAP_KEY)
    frappe.cache().delete_value(SCHEDULE_KEY)


def get_notification_schedule():
    """{frequency: [names], "Days": [names]} of enabled notifications, site-cached."""
    cached = frappe.cache().get_value(SCHEDULE_KEY)
    if cached is not None:
        return cached
    schedule = {}
    for row in frappe.get_all(
        "WhatsApp Notification",
        fields=("name", "event_frequency", "doctype_event"),
        filters={"disabled": 0},
        order_by="modified desc",
    ):
        if row.event_frequency:
            schedule.setdefault(row.event_frequency, []).append(row.name)
        if row.doctype_event in DAYS_EVENTS:
            schedule.setdefault("Days", []).append(row.name)
    frappe.cache().set_value(SCHEDULE_KEY, schedule, expires_in_sec=SCHEDULE_TTL)
    return schedule


def get_notifications_map():
    """Get mapping (site-cached; busted on WhatsApp Notification save)."""
    if frappe.flags.in_patch and not frappe.db.table_exists("WhatsApp Notification"):
        return {}

    cached = frappe.cache().get_value(NOTIFICATION_MAP_KEY)
    if cached is not None:
        return cached

    notification_map = {}
    enabled_whatsapp_notifications = frappe.get_all(
        "WhatsApp Notification",
        fields=("name", "reference_doctype", "doctype_event", "notification_type"),
        filters={"disabled": 0},
    )
    for notification in enabled_whatsapp_notifications:
        if notification.notification_type == "DocType Event":
            notification_map.setdefault(
                notification.reference_doctype, {}
            ).setdefault(
                notification.doctype_event, []
            ).append(notification.name)

    frappe.cache().set_value(NOTIFICATION_MAP_KEY, notification_map)

    return notification_map


def trigger_whatsapp_notifications_all():
    """Run all."""
    trigger_whatsapp_notifications("All")


def trigger_whatsapp_notifications_hourly():
    """Run hourly."""
    trigger_whatsapp_notifications("Hourly")


def trigger_whatsapp_notifications_daily():
    """Run daily."""
    trigger_whatsapp_notifications("Daily")


def trigger_whatsapp_notifications_weekly():
    """Trigger notification."""
    trigger_whatsapp_notifications("Weekly")


def trigger_whatsapp_notifications_monthly():
    """Trigger notification."""
    trigger_whatsapp_notifications("Monthly")


def trigger_whatsapp_notifications_yearly():
    """Trigger notification."""
    trigger_whatsapp_notifications("Yearly")


def trigger_whatsapp_notifications_hourly_long():
    """Trigger notification."""
    trigger_whatsapp_notifications("Hourly Long")


def trigger_whatsapp_notifications_daily_long():
    """Trigger notification."""
    trigger_whatsapp_notifications("Daily Long")


def trigger_whatsapp_notifications_weekly_long():
    """Trigger notification."""
    trigger_whatsapp_notifications("Weekly Long")


def trigger_whatsapp_notifications_monthly_long():
    """Trigger notification."""
    trigger_whatsapp_notifications("Monthly Long")


def trigger_whatsapp_notifications(event):
    """Run cron: the enabled notifications of this frequency, none read from the database on a site without them."""
    for name in get_notification_schedule().get(event) or ():
        try:
            frappe.get_doc("WhatsApp Notification", name).send_scheduled_message()
        except Exception as exc:
            if isinstance(exc, getattr(frappe, "DoesNotExistError", ())):
                clear_notification_cache()
            else:
                frappe.log_error(frappe.get_traceback(), f"WhatsApp Notification {event} trigger failed: {name}")

def outgoing_default():
    """The default outgoing account's name: WhatsApp Settings is the authority."""
    try:
        chosen = frappe.db.get_single_value("WhatsApp Settings", "default_outgoing_account")
    except Exception:
        chosen = None
    if chosen and frappe.db.exists("WhatsApp Account", chosen):
        return chosen
    flagged = frappe.get_all(
        "WhatsApp Account", filters={"is_default_outgoing": 1, "status": "Active"}, pluck="name", limit=2
    )
    return flagged[0] if len(flagged) == 1 else None


def get_whatsapp_account(phone_id=None, account_type='incoming'):
    """map whatsapp account with message"""
    if phone_id:
        account_name = frappe.db.get_value('WhatsApp Account', {'phone_id': phone_id}, 'name')
        if account_name:
            return frappe.get_doc("WhatsApp Account", account_name)
        # A phone_id was supplied but matches NO configured account: never fall
        # back to the default — on a multi-account site that cross-attributes
        # the inbound (wrong account → wrong shop routing / branch visibility).
        # The webhook drops unmatched inbounds via `if messages and not
        # whatsapp_account: return`. Default selection stays for phone_id=None
        # (outgoing / template paths).
        return None

    if account_type != 'incoming':
        name = outgoing_default()
        return frappe.get_doc("WhatsApp Account", name) if name else None

    account_field_type = 'is_default_incoming'
    default_account_name = frappe.db.get_value('WhatsApp Account', {account_field_type: 1}, 'name')
    if default_account_name:
        return frappe.get_doc("WhatsApp Account", default_account_name)

    return None

def format_number(number):
    """Format number."""
    if not number:
        return number
    if number.startswith("+"):
        number = number[1 : len(number)]

    return number