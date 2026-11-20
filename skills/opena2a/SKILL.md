---
name: opena2a
description: >-
  Use when the caller asks for a local Orca role recommendation, a quota-aware
  dispatch for a chosen candidate, a report for that dispatch, or rootorc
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

## Choose

Use the globally installed `opena2a` command for `recommend` and `report`. Run one recommendation for the requested role and task. Use the specialty tag only when the task requires it.

```sh
opena2a recommend --role suborc --task design --json
```

Read the primary, paired worker, fallbacks, exclusions, and observation times. Confirm the candidate, account placeholder, worktree and task file before dispatching. Recheck the active Codex, Grok or default-HOME agy account when activation evidence is stale or somebody may have switched accounts. Stop and recommend again when the account changes or its identity is unclear.

An empty primary includes exclusion reasons. For an unavailable frontier candidate, the caller can choose to wait, split the task, or lower its requirements. Forecasts, weaker workers, `/fast`, reset cards, account switches and concurrency are decisions for the caller.

## Dispatch and report

Use `orca orchestration run-current` to check the caller's Run binding before dispatching. If there is no binding, create a Run for the confirmed work in the same Orca runtime.

Run the script from a terminal in the intended Orca runtime with Python 3.11 or newer. If that Python cannot import OpenA2A, the script follows the installed Skill's symlink to load it from the checkout. On Linux, make `orca-ide` available on PATH or set `ORCA_CLI_COMMAND` to the intended Orca executable.

The launch script checks the cached activation for Codex and default-HOME agy. Run the start report without `--cached` so stale sources can refresh. If the account may have switched since the latest observation, run `opena2a quota refresh` first and confirm the account before dispatch.

### Isolated agy launch

1. Use `opena2a playbook show P-agyw-launch` to check versions and complete Human startup choices, login and trust for the target directory in a temporary terminal. Close it after setup. Run the shared script to create a fresh work terminal and confirm the returned handle and readiness in Orca. Orca receives the account placeholder. The local `opena2a agy-launch` process resolves the isolated profile from the private account file before starting agyw.

   ```sh
   python3 ~/.agents/skills/opena2a/scripts/launch_route.py \
     --route-id '<route-id>' --candidate-id '<candidate-id>' --account '<account>' \
     --worktree '<worktree>' --spec-file '<task-file>'
   ```

2. Record start with the selected route and candidate IDs.

   ```sh
   opena2a report --route-id '<route-id>' --candidate-id '<candidate-id>' --phase start
   ```

3. Run the script again with the confirmed terminal handle and check the Orca dispatch receipt. If reusing an existing isolated terminal, confirm its account and model.

   ```sh
   python3 ~/.agents/skills/opena2a/scripts/launch_route.py \
     --route-id '<route-id>' --candidate-id '<candidate-id>' --account '<account>' \
     --worktree '<worktree>' --spec-file '<task-file>' --terminal '<handle>'
   ```

### Standard Orca launch

Record start immediately before dispatch and run the script once. Check the dispatch receipt.

```sh
opena2a report --route-id '<route-id>' --candidate-id '<candidate-id>' --phase start
python3 ~/.agents/skills/opena2a/scripts/launch_route.py \
  --route-id '<route-id>' --candidate-id '<candidate-id>' --account '<account>' \
  --worktree '<worktree>' --spec-file '<task-file>'
```

For `launch_unverified`, confirm a supported local launch path before starting a worker. For `existing_rootorc`, continue the work in the existing session.

### Finish the report

If the launch outcome is unknown, verify the dispatch state in Orca before attempting another launch. After recording start, you must record `report --phase finish --status cancelled` if launch fails or you abandon it. When an accepted dispatch settles, record its actual result.

```sh
opena2a report --route-id '<route-id>' --candidate-id '<candidate-id>' \
  --phase finish --status completed
```

Status is `completed`, `failed`, or `cancelled`. Use `--human-rating` only for a rating the Human supplied. A paired worker uses its own candidate ID for start and finish. Each new phase refreshes stale source caches once by default. Use `--cached` for a cache-only report. A refresh warning can accompany a successfully recorded outcome. Pool samples reflect shared pool usage and have limited attribution.

Keep task text, local paths and private account identities out of reports. Use the existing Orca escalation or worker completion flow for dispatch exceptions.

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
