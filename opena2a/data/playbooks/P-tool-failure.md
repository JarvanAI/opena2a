# P-tool-failure

An OpenA2A tool tries any installed version and reports a run that failed to
finish its job as a `tool_failed` event. The evidence is `<tool>:<code>`.
a2aops is the fallback: it runs a listed repair or hands the failure to rootorc.

## Procedure

1. Read the event. Match the evidence against the table below.
2. When `repair_run` lists a repair for this event, call it once. The service
   runs the repair, checks the result, then resolves the event as `recovered`
   or escalates it as `operation_failed`.
3. Otherwise escalate. Use `manual_review` for a known failure that needs a
   person or a code change, and `insufficient_evidence` for an unknown code.

| Evidence | Meaning | Repair |
|----------|---------|--------|
| `agy_launch:launch_statusline_skipped` | The agyw profile HOME lacks the default HOME's `statusLine` or `title`. | `agy_display_settings` copies them into every tracked profile HOME. A running session shows them after its next start. |
| `agy_launch:launch_conversation_unavailable` | The requested conversation is in no other agy HOME, or in more than one. | Escalate `manual_review`. |
| `agy_launch:launch_unavailable` | agyw or the profile HOME could not be started. | Escalate `manual_review`. |
| `agy_switch:<code>` | The switch executor stopped before `finish`, or the CLI failed. | Escalate `manual_review`. rootorc reads `opena2a agy switch --plan-id <id> --step status`. |

A repeat of the same failure after resolution opens a new event. While an
escalated event is open, repeats update it instead.
