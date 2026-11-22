# P-rootorc-handoff

## Onboard a project rootorc

“a2a/oa/opena2a backup” means the OpenA2A backup feature.
“Register/initialize OA” means Orca Agent Registry registration through
`orca-a2a-comm`.

1. **Resolve your terminal and identity.** Use your own `ORCA_TERMINAL_HANDLE`
   and the CLI for the selected local Linux Orca runtime. In these commands, use
   `orca` from the managed terminal or substitute the runtime's
   `ORCA_CLI_COMMAND` executable. Use the authority, profile, and optional
   `--db '<registry-db>'` from the directory file configured as
   `registry_config` in the daemon's private `daemon.toml`. Place `--db`
   before the AO subcommand when the source specifies a database.

   ```sh
   orca status --environment local --json
   orca terminal show --environment local --terminal "$ORCA_TERMINAL_HANDLE" --json
   ao agent-registry --authority '<authority>' --profile '<profile>' list
   ao agent-registry --authority '<authority>' --profile '<profile>' show --agent-name '<project>-rootorc'
   ```

   Find your record by its fresh runtime and terminal binding, then use the
   canonical name and role returned by `show`. Use `<project>-rootorc` as the
   placeholder for that name throughout. A missing record, role, or membership
   requires completing the Registry-first workflow below. Resolve any
   conflicting existing binding through `orca-a2a-comm` recovery.

2. **Bind your own Run.** Reuse the current Run if its `coordinator_handle`
   equals your own handle. If you lack a Run for the project, create one from
   the rootorc terminal, then repeat `run-current`. Keep the verified Run ID.

   ```sh
   orca orchestration run-current --environment local --from "$ORCA_TERMINAL_HANDLE" --full --json
   orca orchestration run-create --environment local --from "$ORCA_TERMINAL_HANDLE" --objective '<project objective>' --full --json
   ```

3. **Register the role and binding.** Follow `orca-a2a-comm`'s “Registry-first
   initialization.” For the initial observation or a role update, write a
   private JSON file using the fresh status and terminal receipts. Keep the
   current `binding_ref` when updating the same verified binding. Set
   `observed_at` to the new observation's UTC time.

   ```json
   {
     "agent_name": "<project>-rootorc",
     "brand": "claude",
     "role": "rootorc",
     "binding_ref": "orca:<runtime-id>:<terminal-handle>:<incarnation-id>",
     "observed_at": "<ISO-8601-UTC-time>",
     "binding_diagnostics": {
       "runtimeId": "<runtime-id>",
       "terminalHandle": "<terminal-handle>",
       "incarnationId": "<incarnation-id>",
       "worktreeId": "<worktree-id>",
       "worktreePath": "<absolute-worktree-path>",
       "tabId": "<tab-id>",
       "leafId": "<leaf-id>",
       "executionHostId": "<execution-host-id>"
     }
   }
   ```

   Include `executionHostId` when Orca reports it and map it to the
   directory's `current_host_id` in the source's `host_map`. A binding
   without a host ID requires a known local-only source with `local_only: true`.

   ```sh
   ao agent-registry --authority '<authority>' --profile '<profile>' observe --input '<private-observation.json>'
   ao agent-registry --authority '<authority>' --profile '<profile>' show --agent-name '<project>-rootorc'
   ao agent-registry --authority '<authority>' --profile '<profile>' binding --agent-name '<project>-rootorc'
   ```

   Require `REGISTERED` and `readBackVerified: true` on a write. Check
   that the current record has role `rootorc`, brand `claude`, and the same
   terminal, runtime, incarnation, and worktree as the fresh Orca observation.

4. **Add Run membership.** In the private directory config, use the exact AO
   scope as a source and set `bindings_file` to an absolute, non-symlink path.
   From the verified coordinator terminal run

   ```sh
   opena2a rootorc bind --terminal "$ORCA_TERMINAL_HANDLE" --project '<project-id>'
   ```

   Use `--dry-run` to preview the merge, or supply `--project-name` and
   `--run-title` when creating the entries. The command preserves other
   projects and reuses matching entries. Require `code: bound` and
   `unresolved_assignments: 0` before planning a backup. Resolve outstanding
   assignments in the directory before retrying.

   The version 1 bindings schema for the coordinator assignment looks like
   this.

   ```json
   {
     "schema_version": 1,
     "projects": [
       {"project_id": "<project-id>", "name": "<project>"}
     ],
     "runs": [
       {
         "source": "orca",
         "session_ref": "<runtime-id>",
         "run_id": "<run-id>",
         "project_id": "<project-id>",
         "title": "<project objective>",
         "origin_ref": "orca:run:<run-id>"
       }
     ],
     "tasks": [],
     "assignments": [
       {
         "agent": {
           "authority_id": "<authority>",
           "profile_id": "<profile>",
           "agent_name": "<project>-rootorc"
         },
         "project_id": "<project-id>",
         "run": {"source": "orca", "session_ref": "<runtime-id>", "run_id": "<run-id>"},
         "task_id": null,
         "worktree_path": "<absolute-worktree-path>",
         "origin_ref": "orca:run:<run-id>"
       }
     ]
   }
   ```

5. **Verify the predecessor and backup prerequisites.**

   ```sh
   orca worktree show --environment local --worktree 'id:<worktree-id>' --json
   orca account list --agent claude --json
   opena2a accounts show --json
   opena2a daemon --health --json
   ```

   Match the terminal's full worktree ID and path to a local, non-bare,
   unarchived worktree. Use a live, single-pane Claude Code terminal with
   the default system config (`~/.claude`) and system authentication.
   Verify exactly one tracked Claude account in private `accounts.toml` and
   system Claude attribution in Orca, with no managed Claude accounts or
   process authentication overrides. Check that the daemon is healthy and
   uses the same local runtime, Registry configuration and OpenA2A data
   directory. Have an eligible independent account and model in the rootorc
   routing catalog. For an isolated Antigravity account such as
   `<agy-ultra-N>`, verify its configured `agyw_profile`, login and workspace
   trust using `opena2a playbook show P-agyw-launch`.

## Plan, hand off, and take over

From the verified rootorc terminal run
`opena2a rootorc backup --terminal "$ORCA_TERMINAL_HANDLE"` and keep the
`plan_id` and `handoff_command` from `awaiting_approval`.
Review the ordered candidates and confirm with `opena2a rootorc backup
--confirm <plan-id>`. Any verified Registry rootorc can approve. In the
Human path ask after plan creation and submit the explicit consent in the
same terminal with `--approved-by human --asked-at <UTC-time>`. The same scoped
approval covers launch at the backup threshold and takeover after exhaustion.
The approver can repeat `--route <agent>/<model>/<effort>` to pin planned routes and keep the backup off a nearly exhausted pool.
Use `opena2a rootorc backup --revoke <plan-id>` to stop forward progress.

Inspect `claude_quota_stale` when Orca's observation is older than the
configured freshness window. Wait for a current, attributable reading
before launch. The daemon starts the approved backup in a dedicated tab in
the original worktree. It checks current route eligibility and account pauses.

Use `opena2a rootorc backup --list` to find local plan receipts and
`opena2a rootorc backup --status <plan-id>` to inspect a specific plan.

While quota remains, write the envelope to a new file outside the checkout
with mode 0600 and register it from the predecessor terminal. Use the
`rootorc_backup_ready` alert to refresh it with the latest context.

```sh
(umask 077 && opena2a handoff handoff --summary '<summary>' --output '<private-file>')
opena2a rootorc handoff --plan-id '<plan-id>' --file '<private-file>' --after '<public-turn-id>'
```

Pass `--file` on its own when a verified public turn ID is unavailable.
Pass `--after` on its own to record only a verified checkpoint.

When Claude is confirmed exhausted, run `opena2a rootorc takeover --plan-id
<plan-id> --prepare` from an independent, writable local Orca tab in the
same worktree. The tab can be opened manually and can run a different agent
or model from the plan. An approved plan can be used before its backup
launches. If the predecessor wrote a
handoff but did not register it, pass `--handoff-file <private-file>` during
the first prepare. Use a regular 0600 file inside a 0700 directory you own.
The file can contain an `A2A-Handoff-v1` envelope or a nonempty UTF-8
text or Markdown note. The packet starts with the attached handoff.

Read the packet with
`--read --digest <digest> --offset <offset> --limit 6000` until the receipts
cover the advertised character count. If `handoff_missing` is true, read the
available public dialogue. The daemon sends a Human alert for that case,
and the existing approval covers the takeover.
An agy backup runs takeover from its own tab, and the CLI resolves the real user’s OpenA2A paths from its agyw HOME.

From the replacement run `opena2a rootorc takeover --plan-id <plan-id> --commit`.
The CLI checks the Run, moves its coordinator, updates the canonical Registry
binding and reads both back. Following an uncertain reply, inspect
`opena2a rootorc backup --status <plan-id>` and the two current bindings.
Use the same commit from the backup for an approved partial recovery. A
conflicting third-party binding needs review. The acting backup remains in
place when Claude quota resets.

For an early takeover, include `--approved-by human --asked-at <UTC-time>`
on each `--prepare` and `--commit` that runs before exhaustion. Use the UTC
time when you asked for approval, such as `2024-01-01T00:00:00Z`. The CLI
still verifies the Run and Registry bindings. After reading an independent
handoff, run `--commit --direct` with Human approval to skip packet paging.
At exhaustion, `--commit --direct` can also use an attached handoff or a
fully read packet. Pass `--handoff-file <private-file>` with `--commit --direct`
to supply a private handoff for that commit.

D43 allows one wake prompt in the idle, empty composer of the independently
launched and plan-bound backup. D24 restricts automatic input to that tab.
The daemon verifies its title, incarnation, agent, model, account profile,
and ownership before submitting the fixed takeover command once.
A blocked, ambiguous or unsafe prompt moves to Human handling. The Human
channel receives `rootorc_takeover_due` whether submission succeeds or
requires an operator.

If the Run binding moved and the Registry update failed, inspect the two
recorded sides with `opena2a rootorc backup --status <plan-id>`. Use
`opena2a rootorc takeover --plan-id <plan-id> --reconcile` for fresh readback,
including after expiry or revocation. This writes the observations to the
private plan journal. When the Run points to the verified replacement and
the Registry still points to the predecessor, the original verified terminal
can run `opena2a rootorc takeover --plan-id <plan-id> --rollback` to restore
the Run. Completed takeovers stay in place. An unexpected binding is
reported as a conflict for rootorc or Human review.

## Take over without a backup plan

Open an independent, writable local Orca tab in the same worktree. Obtain
Human approval and use the predecessor's canonical Registry agent name.
The Registry must identify a local rootorc with a unique Run membership for
the current runtime. The Run must still identify that rootorc's terminal as
its coordinator. This supports chain handoffs from Claude, Antigravity,
Codex, or another agent, including when the predecessor process has exited.

```sh
opena2a rootorc takeover --agent '<registry-name>' --commit --approved-by human --asked-at '<UTC-time>' --dry-run
opena2a rootorc takeover --agent '<registry-name>' --commit --approved-by human --asked-at '<UTC-time>'
```

A verified Registry rootorc operator can commit without the Human flags.
The preview reports both terminal handles without writing a plan or either
binding. The commit returns a recovery `plan_id`, updates and verifies both
bindings, and closes superseded backup plans for that Registry identity.
If it returns `transfer_pending`, use the returned `plan_id` with
`--reconcile` to inspect both sides and retry `--commit` from the same tab.

## Diagnose Registry verification

For `registry_unverified`, use the JSON `reason` to identify the failed check.

| Reason | Fix |
| --- | --- |
| `directory_unconfigured` | Configure the daemon's private `registry_config`. |
| `directory_source_error` | Check that each configured Registry scope can be read. |
| `bindings_error` | Check the configured bindings path and its version 1 schema. |
| `record_missing` | Register the live rootorc terminal in its configured scope. |
| `multiple_records` | Resolve competing non-retired bindings through `orca-a2a-comm` recovery. |
| `binding_mismatch` | Compare the Registry incarnation and worktree with the current terminal. |
| `host_not_local` | Verify the source's host mapping or local-only configuration. |
| `unresolved_assignments` | Resolve assignments whose canonical agent is absent from the directory. |
| `role_not_rootorc` | Verify the canonical Registry record has role `rootorc`. |
| `run_membership_missing` | Run the bind command in onboarding step 4 from the Run coordinator. |
