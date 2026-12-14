"""Idle sites: the per-minute receipt sweep and the notification triggers answer without the database."""

import datetime
import unittest
from unittest.mock import Mock, patch

import frappe

from frappe_whatsapp import utils
from frappe_whatsapp import webhook_receipts as receipts
from frappe_whatsapp.frappe_whatsapp.doctype.meta_webhook_receipt import meta_webhook_receipt
from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_notification import whatsapp_notification

NOW = datetime.datetime(2026, 12, 13, 10, 0, 0)


class FakeCache:
    """frappe.cache as a dict: get_value/set_value/delete_value, expiry recorded, never enforced."""

    def __init__(self):
        self.values, self.expiry = {}, {}

    def __call__(self):
        return self

    def get_value(self, key):
        return self.values.get(key)

    def set_value(self, key, value, expires_in_sec=None):
        self.values[key] = value
        self.expiry[key] = expires_in_sec

    def delete_value(self, key):
        self.values.pop(key, None)

    def flush(self):
        self.values.clear()


class BrokenCache(FakeCache):
    def get_value(self, key):
        raise ConnectionError("redis down")

    def set_value(self, key, value, expires_in_sec=None):
        raise ConnectionError("redis down")


class ReceiptSweepIdle(unittest.TestCase):
    def setUp(self):
        self.cache = FakeCache()
        self.sql = Mock(side_effect=self._sql)
        self.due_rows, self.next_due = [], None
        self.enqueue = Mock()
        patches = [
            patch.object(frappe, "cache", self.cache, create=True),
            patch.object(frappe.db, "sql", self.sql),
            patch.object(receipts, "ready", return_value=True),
            patch.object(receipts, "now_datetime", side_effect=lambda: self.now),
            patch.object(receipts, "enqueue_receipts", self.enqueue),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.now = NOW

    def _sql(self, query, values=None, as_dict=False):
        if "MIN(" in query:
            return [(self.next_due,)]
        return [frappe._dict(row) for row in self.due_rows]

    def reads(self):
        return self.sql.call_count

    def test_idle_site_reads_the_table_once_then_rests(self):
        receipts.sweep()
        self.assertEqual(self.reads(), 2)  # the due query, then the earliest-wake query
        self.enqueue.assert_not_called()
        self.assertEqual(self.cache.expiry[receipts.IDLE_KEY], receipts.SWEEP_IDLE_MAX)
        for minute in range(1, 10):
            self.now = NOW + datetime.timedelta(minutes=minute)
            receipts.sweep()
        self.assertEqual(self.reads(), 2, "the hint holds: no table read for the next nine minutes")

    def test_hint_runs_out_after_the_cap(self):
        receipts.sweep()
        self.now = NOW + datetime.timedelta(seconds=receipts.SWEEP_IDLE_MAX)
        receipts.sweep()
        self.assertEqual(self.reads(), 4)

    def test_a_committed_receipt_wakes_the_sweep(self):
        receipts.sweep()
        receipts.wake_sweep()
        self.due_rows = [{"name": "r1", "event_type": "message"}]
        self.now = NOW + datetime.timedelta(minutes=1)
        receipts.sweep()
        self.enqueue.assert_called_once_with(["r1"], {"r1": "message"})

    def test_receipt_committed_during_the_sweep_leaves_no_valid_hint(self):
        # The token is read before the due query: a receipt whose commit lands between the
        # query and the hint write changes the token, so the hint it races never holds.
        original = self._sql

        def commit_during_query(query, values=None, as_dict=False):
            if "MIN(" not in query:
                receipts.wake_sweep()
            return original(query, values, as_dict)

        self.sql.side_effect = commit_during_query
        receipts.sweep()
        self.sql.side_effect = self._sql
        self.now = NOW + datetime.timedelta(minutes=1)
        receipts.sweep()
        self.assertEqual(self.reads(), 4, "the second sweep read the table again")

    def test_hint_ends_at_the_earliest_retry_or_lease(self):
        self.next_due = NOW + datetime.timedelta(seconds=90)
        receipts.sweep()
        self.assertEqual(self.cache.expiry[receipts.IDLE_KEY], 90)
        self.now = NOW + datetime.timedelta(seconds=89)
        receipts.sweep()
        self.assertEqual(self.reads(), 2)
        self.now = NOW + datetime.timedelta(seconds=90)
        self.due_rows = [{"name": "r2", "event_type": "status"}]
        receipts.sweep()
        self.enqueue.assert_called_once_with(["r2"], {"r2": "status"})

    def test_work_found_writes_no_hint(self):
        self.due_rows = [{"name": "r3", "event_type": "message"}]
        receipts.sweep()
        self.assertNotIn(receipts.IDLE_KEY, self.cache.values)
        self.assertEqual(self.reads(), 1)

    def test_redis_flush_never_strands_a_receipt(self):
        receipts.sweep()
        self.cache.flush()
        self.due_rows = [{"name": "r4", "event_type": "message"}]
        self.now = NOW + datetime.timedelta(minutes=1)
        receipts.sweep()
        self.enqueue.assert_called_once_with(["r4"], {"r4": "message"})

    def test_lost_wake_token_alone_invalidates_the_hint(self):
        receipts.wake_sweep()
        receipts.sweep()
        self.cache.delete_value(receipts.WAKE_KEY)  # evicted on its own
        self.due_rows = [{"name": "r5", "event_type": "message"}]
        self.now = NOW + datetime.timedelta(minutes=1)
        receipts.sweep()
        self.enqueue.assert_called_once_with(["r5"], {"r5": "message"})

    def test_unreachable_redis_reads_the_table_every_time(self):
        with patch.object(frappe, "cache", BrokenCache(), create=True):
            self.due_rows = [{"name": "r6", "event_type": "message"}]
            receipts.sweep()
            receipts.wake_sweep()  # never raises
            self.due_rows = []
            receipts.sweep()  # nothing due, the hint write fails quietly
            receipts.sweep()
        self.enqueue.assert_called_once_with(["r6"], {"r6": "message"})
        self.assertEqual(self.reads(), 5)

    def test_failed_retry_wakes_the_sweep(self):
        row = frappe._dict(name="r7", state="Pending", attempts=0, lease_until=None, next_attempt_at=None,
                           received_at=NOW, event_type="message", provider="WhatsApp", payload="{}")
        locked = [row, frappe._dict(row, state="Processing", attempts=1), frappe._dict(row, state="Processing",
                                                                                         attempts=1)]
        with (
            patch.object(receipts, "_lock", side_effect=locked),
            patch.object(receipts, "_consumer", side_effect=RuntimeError("boom")),
            patch.object(receipts, "_unmark_inbound"),
            patch.object(receipts, "wake_sweep") as wake,
            patch.object(frappe.db, "set_value"),
            patch.object(frappe.db, "commit"),
            patch.object(frappe.db, "rollback"),
        ):
            receipts.run_receipt("r7")
        wake.assert_called_once_with()

    def test_index_covers_the_sweep(self):
        with patch.object(frappe.db, "add_index", create=True) as add_index:
            meta_webhook_receipt.on_doctype_update()
        add_index.assert_called_once_with("Meta Webhook Receipt", ["state", "next_attempt_at"])


class NotificationScheduleCache(unittest.TestCase):
    ROWS = [
        frappe._dict(name="N-hourly", event_frequency="Hourly", doctype_event=None),
        frappe._dict(name="N-all", event_frequency="All", doctype_event=None),
        frappe._dict(name="N-days", event_frequency=None, doctype_event="Days Before"),
    ]

    def setUp(self):
        self.cache = FakeCache()
        self.get_all = Mock(return_value=list(self.ROWS))
        self.get_doc = Mock()
        for p in (
            patch.object(frappe, "cache", self.cache, create=True),
            patch.object(frappe, "get_all", self.get_all),
            patch.object(frappe, "get_doc", self.get_doc),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_site_without_notifications_reads_the_database_once(self):
        self.get_all.return_value = []
        for _tick in range(5):
            utils.trigger_whatsapp_notifications_all()
        self.assertEqual(self.get_all.call_count, 1)
        self.get_doc.assert_not_called()
        self.assertEqual(self.cache.expiry[utils.SCHEDULE_KEY], utils.SCHEDULE_TTL)

    def test_only_the_tick_frequency_runs(self):
        utils.trigger_whatsapp_notifications_hourly()
        utils.trigger_whatsapp_notifications_daily()
        self.get_doc.assert_called_once_with("WhatsApp Notification", "N-hourly")
        self.get_doc.return_value.send_scheduled_message.assert_called_once_with()
        self.assertEqual(self.get_all.call_args.kwargs["filters"], {"disabled": 0})

    def test_daily_days_before_after_from_the_cache(self):
        whatsapp_notification.trigger_notifications()
        self.get_doc.assert_called_once_with("WhatsApp Notification", "N-days")
        self.get_doc.return_value.get_documents_for_today.assert_called_once_with()

    def _changes_take_effect(self, change):
        utils.trigger_whatsapp_notifications_all()
        self.get_all.return_value = []
        change()
        self.get_doc.reset_mock()
        utils.trigger_whatsapp_notifications_all()
        self.get_doc.assert_not_called()
        self.assertEqual(self.get_all.call_count, 2)

    def test_insert_and_update_clear_the_cache(self):
        # Frappe runs on_update after insert as well as after every save.
        self.cache.set_value(utils.NOTIFICATION_MAP_KEY, {"Sales Invoice": {}})
        doc = whatsapp_notification.WhatsAppNotification({"name": "N-all"})
        self._changes_take_effect(doc.on_update)
        self.assertNotIn(utils.NOTIFICATION_MAP_KEY, self.cache.values)

    def test_delete_clears_the_cache(self):
        doc = whatsapp_notification.WhatsAppNotification({"name": "N-all"})
        self._changes_take_effect(doc.on_trash)

    def test_rename_clears_the_cache(self):
        doc = whatsapp_notification.WhatsAppNotification({"name": "N-all"})
        self._changes_take_effect(lambda: doc.after_rename("N-all", "N-all-2"))

    def test_migrate_clears_the_cache(self):
        self._changes_take_effect(utils.clear_notification_cache)

    def test_redis_flush_recomputes(self):
        utils.trigger_whatsapp_notifications_all()
        self.cache.flush()
        utils.trigger_whatsapp_notifications_all()
        self.assertEqual(self.get_all.call_count, 2)
        self.assertEqual(self.get_doc.call_count, 2)

    def test_missing_notification_clears_cache_and_continues_tick(self):
        self.get_all.return_value = [
            frappe._dict(name="N-gone", event_frequency="All", doctype_event=None),
            frappe._dict(name="N-live", event_frequency="All", doctype_event=None),
        ]
        live_doc = Mock()
        self.get_doc.side_effect = [frappe.DoesNotExistError("N-gone"), live_doc]
        utils.trigger_whatsapp_notifications_all()
        live_doc.send_scheduled_message.assert_called_once_with()
        self.assertNotIn(utils.SCHEDULE_KEY, self.cache.values)

    def test_on_update_registers_after_commit_invalidation(self):
        after_commit = Mock()
        with patch.object(frappe.db, "after_commit", after_commit):
            doc = whatsapp_notification.WhatsAppNotification({"name": "N-all"})
            doc.on_update()
        after_commit.add.assert_called_once_with(utils.clear_notification_cache)


if __name__ == "__main__":
    unittest.main()
