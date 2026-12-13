# Changelog

Newest entry first. An entry says what changed and why, the lane, and any migration or rollback step.

- Require document permissions and POST-only requests on state-changing WhatsApp API endpoints, stop exposing the bulk-message status sweeper over HTTP, enforce source-record permissions when importing recipients, safely read provider error payloads across handlers, and store Meta's actual reply in notification logs.
