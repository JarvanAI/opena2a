---
name: opena2a
description: >-
  Use when the caller asks for a local Orca role recommendation, a quota-aware
  dispatch, dispatch reporting or audit, or rootorc
  handling OpenA2A daemon health and alerts.
---

# OpenA2A routing

- Use rootorc for Human communication and orchestration. Continue in the existing Claude rootorc session.
- Use suborc for design, review, investigation, research, frontier work, or 3D. A suborc recommendation can include a paired worker with its own candidate ID and quota pool.
- Use worker for execution. Match the task to its configured kind. Ordinary research of existing information is `investigation`. Scientific research is `research`.

## Rootorc daemon checks

At the start of each rootorc turn, run `opena2a daemon --health --json` once. If the service is enabled and the status is `heartbeat_stale`, report that status and the last heartbeat time to the Human. For a pre-enable drill, report the timestamp from a `once` result as the drill time.

Read alerts in your Orca Run mailbox. Once you have seen an alert, record its receipt with `opena2a daemon --ack '<receipt-id>'`. Inspect the event and its recommendation with `opena2a events show '<event-id>'`. After verifying the outcome, record it with `opena2a events resolve '<event-id>' --code verified`. Use `events escalate --help` for the available escalation codes.

Read the latest daily Human summary with `opena2a daemon --summary --json`. The service delivers one summary per local date through its configured Human channel. The private alert file receives the summary when a channel has yet to be configured. Items that need a Human decision are reported immediately.

Codex, Grok and agy account changes remain manual for this release. Read the relevant playbook and confirm authorization before operating on an account. If the service-managed DSH session is enabled, a missing or unknown session requires rootorc review before restoration or replacement.

The private daemon configuration can record an account-operation approval or revocation for a specific account-scoped event. Use one `[[account_authorizations]]` entry with its `event_id`, fixed `operation` and `decision` of `approved` or `revoked`. The daemon reads the entries at startup and records them in the event view. Approval does not activate an unavailable operation. Login remains a Human decision.

Both `--health` and `--ack` use the default data directory `~/.local/share/opena2a` under the service's HOME. From an isolated HOME or when inspecting a drill, set `OPENA2A_DATA_DIR` to the absolute data directory used by the service or drill. `--config` selects the TOML file only. Screen-based checks use fixed messages in the visible terminal screen, so a redraw or scroll can hide a message.

## Choose and dispatch

Use the installed OpenA2A CLI in the intended Orca runtime. On Linux, make
`orca-ide` available or set `ORCA_CLI_COMMAND` to that runtime's CLI.

1. For the same role, task and specialty, run `opena2a strategy version`.
   Reuse the last selection while its version matches. For a new task kind or
   version, read the short list with `opena2a recommend --role worker --task implement --brief`.
   Use `--explain` when you need full reasons or the paired worker ID.
2. Confirm the account placeholder, worktree and task file. If the account may
   have changed, refresh the relevant source with `opena2a quota refresh --source <source>`
   and verify the active account before dispatch. For a new isolated agy setup,
   complete the startup, trust and login checks in `opena2a playbook show P-agyw-launch`.
   To reuse an isolated agy terminal, confirm its account and model and pass
   `--terminal` after `--`.
3. Start and record the dispatch in one command. Pass worker-start arguments
   after `--`. Add `--candidate c-N` for a selected alternative or paired
   worker. Record a deviation with
   `--deviate --agent <agent> --model <model> --effort <effort> --reason <code>`.
   Use `human_directive`, `warm_executor`, `quota_override` or `other` as applicable.
   For `warm_executor`, confirm the existing executor and pass its `--terminal`
   after `--`. If the primary is `existing_rootorc`, continue in that session.
   Review the launch path if `--explain` shows `launch_unverified`.

   ```sh
   opena2a dispatch --role worker --task implement -- --worktree current --spec-file '<task-file>'
   ```

4. Keep the dispatch ID from the one-line receipt. Record the observed outcome
   when it settles. Use `completed`, `failed` or `cancelled`. Use
   `--human-rating` only for a rating the Human supplied.

   ```sh
   opena2a report --phase finish --dispatch-id '<dispatch-id>' --status completed
   ```

## Recover or audit a dispatch

If launch is uncertain, check the Orca receipt or worker list before retrying.
For a confirmed dispatch with a missing start link, use its exact route,
candidate and dispatch IDs. The same command links a legacy start report.

```sh
opena2a report --phase start --route-id '<route-id>' --candidate-id '<candidate-id>' \
  --dispatch-id '<dispatch-id>' --run '<run-id>' --cached
opena2a dispatch audit --run '<run-id>'
```

For a deviation, supply its original `--agent`, `--model`, `--effort` and
`--reason` with the route and dispatch IDs. Use `opena2a strategy check --run
'<run-id>'` to check the recording expectation. Keep task text, local paths
and private account identities out of reports.

## Session handoff

Use `opena2a handoff handoff|continue|distill|search` or the corresponding
`session-*` command. Use a supplied provider and exact session ID or path
directly. Search for the source when it is unknown. For a takeover, use AO's
branch-aware reader when it supports the source and report the observed
coverage. Use `continue --after <turn-id>` with the exact public turn anchor
when it is available.

Keep continuation output in a private file for long dialogues. Capture it
once with a restrictive file mode, record its character count and digest,
and read consecutive slices under the tool output limit. Verify the digest
before continuing a later slice. Preserve public replies and inherited
compaction summaries. Verify later instructions and completion against
current evidence. Keep session IDs, transcripts, indexes and generated
handoff artifacts outside the checkout.

For worktree relocation, start with `opena2a playbook show P-session-relocate`
and the read-only `opena2a session relocate --terminal <handle> --to
<worktree> --dry-run`. Use the same plan ID for approval, execution,
verification and any rollback.

For quota-triggered rootorc succession, read `opena2a playbook show
P-rootorc-handoff`. Use `opena2a rootorc backup --list` to find the plan,
`opena2a rootorc handoff` to register the predecessor's envelope, and
`opena2a rootorc takeover` from the verified backup to read and take over.
