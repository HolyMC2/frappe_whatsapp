# Testing frappe_whatsapp

Two tiers. The bench-free suite runs in every land; the site suites run on a disposable site when
a change reaches the database, permissions or hooks.

## Run what my change touches

```bash
python -m pytest -q tests/test_inbound.py -k <words of the test name>    # no bench, no network
node tests/test_account_health_actions.js                                  # the WhatsApp Account form script
lane test <slug> --profile muelle-hq -- \
  bench --site {site} run-tests --module frappe_whatsapp.frappe_whatsapp.tests.test_site_inbound
lane test <slug> --profile muelle-hq --changed                            # the site modules your lane changed
```

`--changed` takes the site modules the lane's diff touches (no lease when there are none); a change
to app code names its area's `test_site_*` module (table below). A lease skips `bench migrate`
unless the lane changes what a migrate applies.

| Bench-free (`tests/`) | What it proves |
|---|---|
| `test_inbound.py` | webhook signatures and account matching, the Flows endpoint (POST, Meta signature, sent token), coexistence echoes, button payloads, template transport, receipt recipients, the wa_id echo |
| `test_user_ids.py` | customers without a visible number, over Meta's own examples: receive, send, statuses, echoes, calls, shared numbers |
| `test_outbound.py` | the native outbox gateway, the single Meta egress (`transport`), document window and session documents, the native bridge to CRM's outbox, read and typing signals, muted Data Import notices |
| `test_accounts.py` | account health, the site-wide channel (API or wa.me), the ticket number, Flow rows |
| `test_crm_contract.py` | every call into CRM binds to the CRM commit pinned in `.github/workflows/release-ci.yml` (`CRM_REF`); set `CRM_SOURCE` to a checkout of it |

`tests/_frappe_stub.py` stands in for Frappe and raises on any call a test did not patch. Shared
fakes for both tiers (the streamed Graph reply, signed accounts and payloads) are in
`frappe_whatsapp/frappe_whatsapp/tests/fakes.py`.

| Site (`frappe_whatsapp/frappe_whatsapp/tests/`) | What it proves |
|---|---|
| `test_site_inbound.py` | the webhook endpoint and routing, receipts and the receipt pipeline, demo inbound, private inbound media migration, coexistence SQL, customer activity, the Flows endpoint on a site, WhatsApp Flow documents |
| `test_site_outbound.py` | WhatsApp Message and bulk sends, templates and template variables, demo and live egress, delivery to CRM, the legacy outbox guard, notifications and their log retention, the utils, the bulk status report |
| `test_site_accounts.py` | WhatsApp Account, Settings, Profiles, Recipient List, account health SQL, the channel patch |

## Run everything

```bash
CRM_SOURCE=<crm checkout at CRM_REF> python -m pytest -q tests && node tests/test_account_health_actions.js
lane test <slug> --profile muelle-hq -- bench --site {site} run-tests --app frappe_whatsapp
```

The first line is the land gate (`.github/workflows/release-ci.yml` «checks», with ruff and
compileall, run by devflow's `ci_job.py`; about 10 s). The site run takes a few minutes on a lease.

## Flakes

None known in the bench-free tier (no clock, network or database). A land that fails and then
passes on the same sha is recorded by devflow (`devflow flakes --repo frappe_whatsapp`); quarantine
with an owner and an expiry: `devflow flakes quarantine frappe_whatsapp <test id> --owner … --reason …`.
