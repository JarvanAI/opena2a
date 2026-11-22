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
   scope as a source and set `bindings_file` to the absolute path of its
   version 1 bindings JSON. Merge the project, Run and assignment below into
   the existing arrays. Preserve other projects and reuse existing matching
   entries. A coordinator assignment can have `task_id: null`.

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

   Read the effective directory from the OpenA2A environment.

   ```sh
   python3 - <<'PY'
   from opena2a.daemon.service import load_daemon_config
   from opena2a.directory import read_directory

   snapshot = read_directory(load_daemon_config().directory, private_binding=True)
   print(snapshot["classification"], snapshot["unresolved_assignments"])
   print([(row["authority_id"], row["profile_id"], row["status"]) for row in snapshot["sources"]])
   for agent in snapshot["agents"]:
       if agent.get("orca_binding"):
           print(agent["key"], agent["role"], agent["host_status"], agent["orca_binding"],
                 agent["worktree_path"], [member["run"] for member in agent["memberships"]])
   PY
   ```

   Require classification and every source status to be `ok`, with
   `unresolved_assignments` equal to zero. Verify exactly one non-retired
   record bound to your runtime and handle, with the expected incarnation,
   worktree and role, `host_status: local`, and the membership key
   `["orca", "<runtime-id>", "<run-id>"]`. Resolve other stale or conflicting
   rootorc claims before daemon routing.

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
`plan_id` from `awaiting_approval`.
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
<plan-id> --prepare` from the independent backup. Read the packet with
`--read --digest <digest> --offset <offset> --limit 6000` until the receipts
cover the advertised character count. If the envelope or checkpoint is
missing, read the available public dialogue. The daemon sends a Human alert
for that case, and the existing approval covers the takeover.
An agy backup runs takeover from its own tab, and the CLI resolves the real user’s OpenA2A paths from its agyw HOME.

From the backup run `opena2a rootorc takeover --plan-id <plan-id> --commit`.
The CLI checks the Run, moves its coordinator, updates the canonical Registry
binding and reads both back. Following an uncertain reply, inspect
`opena2a rootorc backup --status <plan-id>` and the two current bindings.
Use the same commit from the backup for an approved partial recovery. A
conflicting third-party binding needs review. The acting backup remains in
place when Claude quota resets.

D43 allows one wake prompt in the idle, empty composer of the independently
launched and plan-bound backup. The daemon verifies the tab title,
incarnation and ownership, then submits the fixed takeover command once.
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
