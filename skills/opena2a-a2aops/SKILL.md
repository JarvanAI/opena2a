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

For an event assigned `P-agy-global-switch`, call `agy_switch_status` with
the same event ID. It returns fixed recovery and observation states for the
linked plan. Follow the `agy-global-switch` Skill. If rootorc approval is
absent, a2aops can ask Human whether they approve the plan and use a verified
local Orca CLI to record an explicit yes. When working through the event
harness alone, have a local operator handle the question and approval from
the same terminal. Report `observing` as pending and use
`insufficient_evidence` if the observation is missing.

For a `tool_failed` event, follow `P-tool-failure`. When `repair_run` is
available, call it once with the listed repair. The service runs the repair,
checks it and records `recovered` or `operation_failed`.

The DSH scope exposes the event and playbook tools, the agy receipt for the
assigned switch event and the repairs listed for a reported failure. Account
operations, login, command execution, other events, terminal actions and
arbitrary files are outside the scope. For uncertainty, escalate with
`insufficient_evidence`.

The service owns the persistent session and reuses it for subsequent events.
A missing original session requires rootorc review before replacement.
