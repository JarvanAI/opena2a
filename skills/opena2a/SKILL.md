---
name: opena2a
description: >-
  Use when the caller asks for a local Orca role recommendation, a quota-aware
  dispatch for a chosen candidate, or a report for that dispatch.
---

# OpenA2A routing

- Use rootorc for Human communication and orchestration. Continue in the existing Claude rootorc session.
- Use suborc for design, review, investigation, research, frontier work, or 3D. A suborc recommendation can include a paired worker with its own candidate ID and quota pool.
- Use worker for execution. Match the task to its configured kind. Ordinary research of existing information is `investigation`. Scientific research is `research`.

## Choose

Run one recommendation for the requested role and task. Use the specialty tag only when the task requires it.

```sh
opena2a recommend --role suborc --task design --json
```

Read the primary, paired worker, fallbacks, exclusions, and observation times. Confirm the candidate, account placeholder, worktree and task file before dispatching. Recheck the active Codex, Grok or default-HOME agy account when activation evidence is stale or somebody may have switched accounts. Stop and recommend again when the account changes or its identity is unclear.

An empty primary includes exclusion reasons. For an unavailable frontier candidate, the caller can choose to wait, split the task, or lower its requirements. Forecasts, weaker workers, `/fast`, reset cards, account switches and concurrency are decisions for the caller.

## Dispatch and report

Use `orca orchestration run-current` to check the caller's Run binding before dispatching. If there is no binding, create a Run for the confirmed work in the same Orca runtime.

1. For `agyw`, have the target isolated HOME complete startup, login and directory trust in a temporary terminal, then close that terminal. Invoke the script below to create the work terminal. It starts the confirmed task with agy's permission prompts disabled, matching Orca's native worker startup. Check its returned handle and readiness in Orca. To use that terminal for dispatch, repeat the command with `--terminal <handle>` after the start report. Confirm the selected agy account and model when reusing an existing isolated terminal.
2. Immediately before dispatch, record the selected candidate. For a paired worker, use that worker's candidate ID and report it separately.

   ```sh
   opena2a report --route-id '<route-id>' --candidate-id '<candidate-id>' --phase start
   ```

3. From an Orca terminal in the intended runtime, run the shared script with the route ID, candidate ID, account placeholder, worktree and local task file. It resolves any isolated profile from private config.

   ```sh
   python ~/.agents/skills/opena2a/scripts/launch_route.py \
     --route-id '<route-id>' --candidate-id '<candidate-id>' --account '<account>' \
     --worktree '<worktree>' --spec-file '<task-file>'
   ```

   Check the Orca dispatch receipt. For `launch_unverified`, confirm a supported local launch path before starting a worker. For `existing_rootorc`, continue the work in the existing session. On an unknown launch outcome, verify the Orca dispatch state before attempting another launch.

4. When an accepted dispatch settles, record its actual result.

   ```sh
   opena2a report --route-id '<route-id>' --candidate-id '<candidate-id>' \
     --phase finish --status completed
   ```

   Status is `completed`, `failed`, or `cancelled`. Use `--human-rating` only for a rating the Human supplied. Start and finish each refresh stale source caches once by default. Use `--cached` for a cache-only report. A refresh warning can accompany a successfully recorded outcome. Pool samples reflect shared pool usage and have limited attribution.

Keep task text, local paths and private account identities out of reports. Use the existing Orca escalation or worker completion flow for dispatch exceptions.
