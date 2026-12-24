---
name: opena2a
description: >-
  Use for any project's rootorc backup, succession, handoff, takeover, or
  Claude quota near exhaustion, including "build my backup agent tab",
  "建你的a2a备份agent tab", "建你的oa备份agent tab", and "建你的opena2a备份agent tab".
  Also use for local Orca role recommendations, quota-aware dispatch,
  dispatch reporting or audit, and OpenA2A daemon health and alerts.
  Use for native OA registration and cross-project or cross-Run Orca mail.
  Also use to continue another agent's session, including a prompt that
  starts "Continue work from the prior Orca session".
---

# OpenA2A routing

- Use rootorc for Human communication and orchestration.
- Use suborc for design, review, investigation, research, frontier work, or 3D. A suborc recommendation can include a paired worker with its own candidate ID and quota pool.
- Use worker for execution. Match the task to its configured kind. Ordinary research of existing information is `investigation`. Scientific research is `research`.

## Empirical routing & review guardrails (ADR 0011)

- **Closed-book code/spec review**: Default to **1 strong reviewer** (`opena2a recommend --role suborc --task review`, Astra first). When reviewing the coordinator's own output, never self-review in the same session; use `--exclude-vendor <author-family>` to dispatch 1–2 clean cross-family reviewers. Reserve a full 3-family triad strictly for high-uncertainty open-ended architecture, selection, or external-ecosystem decisions (>1 person-week error cost).
- **Coding difficulty tiering**: Prefer `gpt-6.2-sol/high` for daily hard multi-file edits (best quality/regression/quota balance) and escalate to `gpt-6.3-astra/high` for ceiling-breaking work. Reserve `grok` for standard/medium implementation, audit, or expiring-quota work—avoid sending 8+ file complex state-machine rewrites to solo `grok`.
- **Planner + slower worker handoff**: Only split into `strong planner -> cheaper/slower worker` when clearing expiring worker quota or fanning out 1 plan to multiple parallel workers; single serial hard bug fixes perform faster and more reliably with a single strong coder.
- **Prompt hygiene**: Do not add PUA emotional-pressure prompts or generic "check everything, don't stop early" nudges to dispatch specs (empirical zero capability gain plus higher regression/boundary-probing risk). Rely on explicit contracts and minimal-change constraints; keep writing-style rules strictly on-demand for human-facing prose.
- **Eval & reproducible dispatch seams**: Use `--pin-model <agent/model[/effort]>` and repeatable `--exclude-vendor <vendor>` on `opena2a recommend`, and pass `--usage-json <path>` to `opena2a report --phase finish` when recording dispatch-level token/version telemetry into `dispatch_usage`.

## Domain & Claude 5.6 safeguard guardrails

- **LLM pretraining & biomedicine (avoid Claude)**: For tasks in **LLM pretraining** or **biomedicine**, always pass `--domain pretraining` or `--domain biomed` (or `--exclude-vendor anthropic`) to `opena2a recommend` and `opena2a dispatch` so all Anthropic/Claude models (`claude/*` and `antigravity/claude-*`) are excluded across `rootorc`, `suborc`, and `worker`. Do not use Claude as `rootorc` in these domains (use Gemini Neon or Codex GPT-6.3 Astra instead).
- **Claude 5.6 (`opus` + `sonnet`) safeguard-hit fallback** (applies **only** to Claude 5.6 models — never other versions or vendors; full SOP in `opena2a playbook show P-safeguard-fallback`):
  1. When a Claude 5.6 run (`claude/opus`, `claude/sonnet`, or explicit `claude-opus-5-6*` / `claude-sonnet-5-6*`) hits Anthropic's safeguard refusal, finish the refused dispatch as `failed` (`opena2a report --phase finish --dispatch-id '<id>' --status failed`).
  2. Retry **once** downgraded to **Opus 5.5** using the exact same task spec (both Opus 5.6 and Sonnet 5.6 downgrade to Opus 5.5; never obfuscate or disguise prompts to bypass safeguards): prefer `claude/claude-opus-5-5` at matching effort via `--deviate --agent claude --model claude-opus-5-5 --effort <effort> --reason safeguard_fallback` (or `antigravity/claude-opus-5-5` / `claude-opus-5-5-high` if Claude Pro is unavailable and AGY Ultra is available).
  3. If the Opus 5.5 retry also hits safeguard or fails, mark it `failed`, **accept this lane as failed** (stop retrying), and **notify the Human** explicitly with what failed.

## Hand off work to Codex

Prefer `orca orchestration worker-start` for new work so Codex receives the native dispatch preamble.
For an existing Codex tab, use `opena2a agent send --type handoff` and lead with the user-authorized scope.
Name the immediate zero-risk, read-only first step so Codex can start without secondary confirmation.

## Register with OA and exchange mail

1. In the live Orca terminal, register its canonical name with `opena2a agent init <name>`.
2. Send across projects or Runs within the Registry scope with
   `opena2a agent send --to <name> --subject "..." --body "..."`.
3. Read new mail with `opena2a agent check`. It marks the returned batch as read.
   A coordinator reads its Run mailbox by default. A standalone tab reads its terminal mailbox.
4. Use the message's `id` from `messages` to reply with
   `opena2a agent reply --id <msg_id> --body "..."`.

## Backup a rootorc

“a2a/oa/opena2a backup” means the OpenA2A backup feature.

1. Resolve your own canonical name and role from the Registry using your
   live Orca terminal binding and `opena2a registry show`. If the record,
   role, or Run membership is missing, follow the onboarding steps in
   `opena2a playbook show P-rootorc-handoff`. Use `opena2a agent init` to
   register the live terminal, then run
   `opena2a rootorc bind --terminal "$ORCA_TERMINAL_HANDLE" --project '<project-id>'`
   for onboarding step 4, then read back your identity.
2. Follow the playbook preflight. Require one tracked system Claude account,
   a live system-config Claude Code process, an Orca Run you coordinate,
   exactly one matching local Registry binding with role `rootorc` and that
   Run membership, zero unresolved assignments, and the same local worktree.
   Verify daemon health and at least one eligible backup route.
3. Run `opena2a rootorc backup --terminal "$ORCA_TERMINAL_HANDLE"`. Keep the
   `plan_id` and `handoff_command` from `awaiting_approval`. Review the ordered candidates and
   have a verified Registry rootorc run `opena2a rootorc backup --confirm
   <plan-id>`. For explicit Human approval, add `--approved-by human
   --asked-at <UTC-time>` in the same terminal that asked after plan creation.
   The approver can repeat `--route <agent>/<model>/<effort>` to pin planned routes and keep the backup off a nearly exhausted pool.
4. Before exhaustion, create a private handoff envelope with `opena2a session
   handoff` and register it from the predecessor with `opena2a rootorc handoff
   --plan-id <plan-id> --file <private-file> --after <public-turn-id>`. The
   daemon launches the approved backup near exhaustion in the same worktree.
   On confirmed exhaustion it can wake only the verified, idle tab launched
   by that plan.
5. From an independent local tab in the same worktree, run
   `opena2a rootorc takeover --plan-id <plan-id> --prepare` after exhaustion.
   A manually opened tab can use the plan even before its backup launches.
   If the predecessor left an unregistered private handoff,
   add `--handoff-file <private-file>` on the first prepare. Use
   `--read --digest <digest> --offset <offset>` until the receipts cover
   the full packet, then `--commit`. Verify `taken_over`
   and the new Run coordinator and Registry binding.

For an approved early takeover, add `--approved-by human --asked-at <UTC-time>`
to each `--prepare` or `--commit` before exhaustion. After reading a separate
handoff, use `--commit --direct` with that Human approval to skip packet paging.

Without a plan, use `opena2a rootorc takeover --agent <registry-name> --commit
--approved-by human --asked-at <UTC-time>` from an independent local tab in the
same worktree. This also supports a predecessor that already took over using
Antigravity, Codex, or another agent. Add `--dry-run` to preview the transfer.
If it returns `transfer_pending`, keep the returned `plan_id` and resume with
`takeover --plan-id <plan-id> --commit` from the same replacement tab.

Use `opena2a rootorc backup --status <plan-id>` to inspect daemon review or
recovery. See `opena2a playbook show P-rootorc-handoff` for commands and
recovery steps.

| Code | Fix |
| --- | --- |
| `registry_unverified` | Use the JSON `reason` and the playbook's “Diagnose Registry verification” table. For `run_membership_missing`, bind the current Run in onboarding step 4. |
| `run_unverified` | Read `orca orchestration run-current` with your handle. Create a Run if needed and verify that Orca reports your terminal as its coordinator. |
| `claude_account_unverified` | Configure exactly one tracked Claude account and verify the terminal uses the system Claude config and authentication. |
| `backup_routes_unavailable` | Run `opena2a models inventory` and check the rootorc routing rules for an eligible independent route with a tracked, usable account and matching launch profile. |
| `target_unverified` | Compare the terminal's full worktree ID and real path with `orca worktree show`. Use the matching local, active, non-bare worktree. |
| `backup_plan_exists` | Find the existing plan with `opena2a rootorc backup --list`. Use its status to resume or follow the playbook's recovery steps. |
| `unsupported_version` | The Orca runtime lacks the launch capabilities the selected route needs. Update Orca or choose another route before retrying. |

## Rootorc daemon checks

At the start of each rootorc turn, run `opena2a daemon --health --json` once. If the service is enabled and the status is `heartbeat_stale`, report that status and the last heartbeat time to the Human. For a pre-enable drill, report the timestamp from a `once` result as the drill time.

Read alerts in your Orca Run mailbox. Once you have seen an alert, record its receipt with `opena2a daemon --ack '<receipt-id>'`. Inspect the event and its recommendation with `opena2a events show '<event-id>'`. After verifying the outcome, record it with `opena2a events resolve '<event-id>' --code verified`. Use `events escalate --help` for the available escalation codes.

A `tool_failed` alert means an OpenA2A tool tried the installed versions and could not finish. Its evidence is `<tool>:<code>`. With `a2aops = true` in the daemon configuration, a2aops runs a listed repair first and resolves the event as `recovered`; an escalated one is yours to fix. `opena2a playbook show P-tool-failure` lists the codes and repairs.

Read the latest daily Human summary with `opena2a daemon --summary --json`. The service delivers one summary per local date through its configured Human channel. The private alert file receives the summary when a channel has yet to be configured. Items that need a Human decision are reported immediately.

Grok and agy account changes remain manual for this release: read the relevant playbook and confirm authorization before operating on an account. For **Codex quota exhaustion**, Human grants standing authorization to run `codex-auth switch <profile>` directly once a compatible target account has capacity—no need to pause or wait for unrelated open Codex sessions to go idle, because `codex-auth switch` does not interrupt an in-flight turn (then record `opena2a quota switch-complete --agent codex --account '<account>'` per `opena2a playbook show P-codex-switch`). If the service-managed DSH session is enabled, a missing or unknown session requires rootorc review before restoration or replacement.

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

## Agent Session (AS)

Use `opena2a session --help` for the full command list. Use `opena2a session
handoff` to create an envelope, `continue` to read public dialogue, `distill`
to extract decisions, and `search` to find sessions. `opena2a handoff` and the
corresponding `session-*` scripts remain compatibility aliases.

Use a supplied provider and exact session ID or path directly. Search for the
source when it is unknown. Read any provider's transcript (Claude Code, Codex,
Grok, Antigravity, Cursor) through the unified `opena2a session continue`
command:

- Short sessions: `opena2a session continue --file <path>` (or `--dir`/`--session`)
  prints the cropped public dialogue directly.
- Large or active sessions: first run `opena2a session continue --file <path> --inspect`
  (optionally with `--view layered` or `--full`) to inspect size, `compactions`,
  `limitations`, `deferred_reports`, `sha256`, and `selection_id`. Then read
  pinned pages with `--sha256 <sha> --selection-id <id> --cursor <offset> --chars 12000 --json`
  following `next_cursor` until `done`, or start from the end with `--tail --json`
  and walk backward via `--cursor <prev_cursor> --chars <prev_chars>`.
- In `--view layered`, long agent reports (>1200 chars) render as previews;
  expand one with `--view full --sha256 <sha256> --cursor <full_start> --chars <min(len, 12000)>`
  (paging with `next_cursor` through `full_end`, preserving `--full`/`--after`).
- For Claude Code transcripts, `opena2a session inspect` and `opena2a session read`
  remain compatibility aliases.

An Orca hand-off prompt ("Continue work from the prior Orca session") names
the original agent and gives a transcript path. Read that path with
`opena2a session continue --file <path>` (adding `--inspect`, `--tail`, or
`--view layered` as needed) rather than parsing raw files directly. It selects
the public dialogue across compactions, which raw files hide behind tool output;
a Grok `chat_history.jsonl` path automatically reads the full `updates.jsonl`
beside it. In focused mode, use `--tail --json` and step backward with
`prev_cursor` only as far as the task needs. Without a path, Orca sent only a
recent terminal capture: `search` for a phrase from it within the original
working directory's project, then read the matching session.

Use `continue --after <turn-id>` when an exact public turn anchor is available.
For an unanchored takeover, the built-in reader reports `claude_branch_reader`
or `claude_branch_reader_partial` when it can select a branch. Report the
observed coverage.

Keep continuation output in a private file for long dialogues. Capture it
once with a restrictive file mode, record its character count and digest,
and read consecutive slices under the tool output limit. Verify the digest
before continuing a later slice. Preserve public replies and inherited
compaction summaries. Verify later instructions and completion against
current evidence. Keep session IDs, transcripts, indexes and generated
handoff artifacts outside the checkout.

When the `continue` header reports `compactions=N`, the output holds every
user message, the latest `[compaction summary]` in place of the assistant
replies it restates, and the whole dialogue after it. Read from the summary to
the end first: it matches what the source agent resumes with. Then check the
earlier user messages for constraints and requests the summary dropped. Rerun
with `--full` when an earlier user message only makes sense next to the reply
it answered. A Codex remote summary is encrypted and a note stands in its
place, so that output keeps every earlier reply.

For worktree relocation, start with `opena2a playbook show P-session-relocate`
and the read-only `opena2a session relocate --terminal <handle> --to
<worktree> --dry-run`. Use the same plan ID for approval, execution,
verification and any rollback.
