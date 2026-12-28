# Changelog

Newest entry first. An entry says what changed and why, the lane, and any migration or rollback step.

## The site hears what Meta does with its templates (lane plantillas-que-hacen-falta, with doco, doco_marketing, taller and crm)

- **Why:** the sync read only the first page, the first language of a name and the first account that worked, and a template Meta paused, moved to marketing or dropped was noticed when a notice failed.
- **Change:** `template_sync.py` reads every page of every account daily and matches by Meta's id, then name and language; one Meta no longer lists becomes `MISSING`, only after a whole read. State, category and quality events write the row, ask Meta for the state now (events come late, twice or out of order) and call the new hook `whatsapp_template_changed(name, before, after)`.
- **Change:** `whatsapp_template_defaults` also takes a dict saying which function sends the template (`template_vars.needs()`); samples are kept as JSON and the comma form is still read; codes and document headers can be asked for; deleting checks the links before Meta and deletes one language, not all; `retire()` puts one away and back.
- **Tests:** `tests/test_templates.py`, `test_site_outbound.py`, `test_site_inbound.py`. Migration: three read-only fields on WhatsApp Templates. Rollback: revert.

## Opening Sales Invoices send no WhatsApp Notification (lane saldo-inicial-no-avisa)

- **Why:** an opening Sales Invoice (`is_opening = "Yes"`) imported from an old system triggered configured WhatsApp Notifications on submit and on scheduled `Days After` runs.
- **Change:** added `is_opening_sales_invoice` in `whatsapp_notification.py` and returned early in `WhatsAppNotification.send_template_message` when `doctype == "Sales Invoice"` and `is_opening == "Yes"`. Normal Sales Invoices (`"No"` / empty) and Purchase Invoices keep their notifications.
- **Tests:** `test_site_outbound.py::TestWhatsAppNotification::test_opening_sales_invoice_sends_no_whatsapp_notification` on a full-retail lease (observed failing without the fix, passing with it). No settings or migration. Rollback: revert.

## WhatsApp accounts leave Graph versions that end (lane whatsapp-version-vigente)

- **Why:** Meta stops answering Graph v21.0 on 2027-01-21. Each WhatsApp Account keeps its version by hand and nothing raised it: the accounts in production were on v21.0.
- **Change:** a patch moves an account whose version ended, or ends within six months, to v25.0 (until 2028-07-29); it never lowers one. A new account starts on v25.0 instead of empty. A test fails 90 days before that version ends.
- **What changes in v24 and later for what we call:** the delivery notice drops its `conversation` object outside free entry windows. Nothing reads the id it left on the message.
- **Migration:** the patch. **Rollback:** write the old version back on the account, while Meta still answers it.

## A customer who hides their phone number is received, answered and called (lane whatsapp-sin-telefono, with crm and doco_marketing; not deployed)

- **Why:** a WhatsApp customer with a username can write without their number; Meta then sends only the id they have for this business (BSUID, `US.1349…`). The receiver demanded digits, so the receipt ended `Failed` and nobody saw the message. Every echo from the WhatsApp Business app failed too since Meta added `contacts` to it, and a shared contact card or a change of number was never stored. Meta's page: https://developers.facebook.com/documentation/business-messaging/whatsapp/business-scoped-user-ids
- **Two names, two fields:** the id goes in the new `WhatsApp Message.wa_user_id`, never in `from`, `to` or a profile's number. The new doctype WhatsApp User ID keeps which number belongs to each id, per WhatsApp Business Account, as signed notices say it: messages, delivery statuses, echoes and calls.
- **One customer:** a message with only the id takes the number Meta gave before. When the number comes later, their earlier rows take it and the apps hear the hook `whatsapp_number_known`. Only WhatsApp's own share button (`origin: contact_request`) says a number is the sender's; any other card can be somebody else's.
- **Sending:** a request names a number in `to` and an id in `recipient`, never both; the outbox, the synchronous path, calls, call permission, read marks and the 24 h window accept either. `request_contact_info` is a valid interactive message.
- **A notice without user ids** makes the same row as before.
- **Tests:** bench-free `tests/test_user_ids.py` over Meta's own examples (`frappe_whatsapp/frappe_whatsapp/tests/fixtures/username_webhooks.json`); end to end in crm `test_whatsapp_hidden_number`.
- **Migration:** a doctype, a column with its index, and the patch `remember_user_ids`, which reads the kept receipts so a known customer who hides their number tomorrow stays in their chat. **Settings and own shops:** nothing to switch on. After the deploy, `bench --site <site> execute frappe_whatsapp.webhook_receipts.retry_hidden_senders --kwargs "{'days': 7}"` brings back the messages already refused: they enter the inbox as new, and nothing older than 24 h is answered by the bot. **Rollback:** revert; the column and the doctype can stay.

## The bench CI runs what production runs (lane ci-whatsapp-produccion; no app change)

- **Why:** every push to master since 2026-12-13 left `CI` red. It ran MariaDB 10.6, where a stale snapshot is not refused, so the concurrent-delivery test could not see the race it proves; and it installed the moving tip of Frappe's `version-16`, where an upstream change broke another test.
- **Change:** `ci.yml` uses `mariadb:11.8` and Frappe `v16.60.2`, as production and the other apps' CI do. Move the Frappe tag with muelle's `build/source-lock.json`.

## Voice calls on a WhatsApp number (lane llamadas-whatsapp, with crm; not deployed)

- **Why:** Meta delivers a customer's WhatsApp call through the `calls` webhook field, which this app ignored, and nothing here could place, answer or end one.
- **Change:** `call_events` splits a `calls` delivery into one receipt per event (type `call`, ahead of waiting messages in `short`) and hands it to the apps listed in the `whatsapp_call_event` hook, in the site's words and time; a customer's answer to a permission request goes to `whatsapp_call_permission` and is not stored as a message. `calling` is the client of the Calling API: place, answer (`pre_accept`, then `accept`), reject, hang up, read the permission, read and write the number's calling settings, and add `calls` to the app's webhook subscription without touching its address or other fields. Meta's refusals become reason codes. The send guard lets out exactly one more body with a recipient, `connect` on the number's own `/calls`; the outbox accepts `call_permission_request`. Demo accounts answer like Meta.
- **Tests:** bench-free `tests/test_calls.py`.
- **Settings and own shops:** nothing to switch on here; the switch lives in crm. Without a handler the events stay Ignored, as before. Two read-only fields on WhatsApp Account that crm writes: `calls_enabled` and `calls_hours_hash`. Rollback: turn calls off in crm, then revert.

## Idle-site fast exits for the per-minute receipt sweep and scheduled WhatsApp notifications (lane perf-marketing-wa-ai-cache-crons; not deployed)

- **Why:** on idle tenants, `webhook_receipts.sweep` (`* * * * *`) queried `tabMeta Webhook Receipt` every minute with no index on `(state, next_attempt_at)` (scanning every processed receipt kept on the site), and `utils.trigger_whatsapp_notifications_*` (`all`, `hourly`, `daily`, ...) plus `whatsapp_notification.trigger_notifications` queried `tabWhatsApp Notification` on every scheduler tick even when no notifications were configured.
- **Change:** `webhook_receipts.sweep` writes a Redis idle hint (`meta_receipt_sweep_idle`, capped at 600 s or the earliest retry/lease) paired with a wake token (`meta_receipt_sweep_wake`) bumped whenever `record_events` commits or `run_receipt` schedules a retry; missing, evicted, or unreachable Redis falls back to reading the table immediately without stranding receipts. `meta_webhook_receipt.on_doctype_update` (also wired in `hooks.after_migrate` for existing sites) adds the composite index `["state", "next_attempt_at"]` on `Meta Webhook Receipt`. `utils.get_notification_schedule` caches enabled scheduled and `Days Before`/`Days After` notifications in Redis (`whatsapp_notification_schedule`, 600 s TTL), invalidated immediately via `clear_notification_cache` on `WhatsAppNotification.on_update`, `on_trash`, `after_rename`, and `hooks.after_migrate`.
- **Tests:** bench-free `tests/test_scheduler_idle.py` (21 tests: idle rest/expiry, commit wake, race between query and hint write, retry/lease boundary, Redis flush/eviction/outage resilience, retry wake, index creation, notification schedule caching, frequency dispatch, daily `Days Before`/`Days After`, and cache invalidation on update/delete/rename/migrate/flush). Verified full `release-ci.yml checks`, `jargon_guard`, and `gitleaks`.
- **Settings and own shops:** nothing to switch on; applies automatically to every tenant after deploy and `bench migrate` (which adds the receipt sweep index and clears the notification cache). Rollback: revert; the composite index is harmless to leave or drop.

## WhatsApp Flow actions need write on the flow; recipient imports are capped; bulk completion counts once per recipient (lane whatsapp-flow-marketing-sec; not deployed)

- **Why:** the WhatsApp Flow form's actions (`create_on_whatsapp`, `upload_flow_json`, `publish_flow`, `deprecate_flow`, `delete_from_whatsapp`, `get_flow_preview`, `send_test`, `get_flow_status`, `sync_from_whatsapp`) took POST only, but Frappe's `run_doc_method` checks only read, so a user who could read a flow could publish, delete or test-send it with the account's token. `import_recipients` read as many records as the caller asked for, a negative limit included. `schedule_bulk_messages` was no API method and no scheduled job either: nothing ran it. Each bulk worker added one to `sent_count` from the value it had loaded, so concurrent workers lost counts and the bulk never closed; a failed send set «Partially Failed» and the last worker could still overwrite it with «Completed».
- **Change:** every flow action starts with a write check on the flow and a read check on its WhatsApp Account, before any Meta call. A caller that has already authorized the user for one known flow sets `flow.flags.ignore_permissions`; the check and the action's own `save()` honour it (doco_marketing's Forms hub does this for a CRM manager's own form; same lane). `import_recipients` takes a whole number from 1 to 5000 (`MAX_IMPORT_RECIPIENTS`); an empty limit (the list form sends 0) reads at most 5000. `schedule_bulk_messages` is removed. A bulk worker keeps its send (commit), then adds one with a single `UPDATE … sent_count = sent_count + 1` that starts the new transaction, so MariaDB's snapshot isolation never refuses it; the worker that reaches the total closes the bulk «Completed», or «Partially Failed» when any send failed. A failed message insert is rolled back to a savepoint and logged.
- **Tests:** bench-free `tests/test_flow_actions_and_bulk.py` (12: the import limit, the flow gate and its flag, every action refused before Meta, the count's commit-then-update order and closing statuses). Site `test_site_security`: `TestFlowActions` (an outsider is refused on all nine actions with no Meta call or test message; with the flag the publish goes through), `TestBulkCompletion` (closing statuses, and a count another session committed after this worker's snapshot is kept), the import refuses five bad limits and caps an empty one; the sweeper's tests are gone with it.
- **Settings and own shops:** nothing to switch on. Only System Manager has DocPerms on WhatsApp Flow, so Desk use is unchanged. Rollback: revert; no patch, no schema.

## WhatsApp API permissions, POST-only and notification logs

- Require document permissions and POST-only requests on state-changing WhatsApp API endpoints, stop exposing the bulk-message status sweeper over HTTP, enforce source-record permissions when importing recipients, safely read provider error payloads across handlers, and store Meta's actual reply in notification logs.
