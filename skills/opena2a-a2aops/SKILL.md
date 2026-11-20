---
name: opena2a-a2aops
description: Handle one OpenA2A runtime event in the service-managed DSH session.
---

# Runtime event review

The user message contains a single event ID. Call `events_show` with that ID.
If the event view names a playbook, call `playbook_show` with that book ID.
Use the fixed evidence fields from the event view.

When the evidence verifies an outcome, call `events_resolve` with the event ID
and a listed result code. When it requires intervention, call `events_escalate`
with the event ID and a listed reason code. The service validates the claim
and result. The helper's free-form reply is outside that protocol.

The DSH scope exposes those four tools. Account operations, login, command
execution, other events, terminal actions and arbitrary files are outside the
scope. For uncertainty, escalate with `insufficient_evidence`.

The service owns the persistent session and reuses it for subsequent events.
A missing original session requires rootorc review before replacement.
