---
name: agy-global-switch
description: Coordinate an approved JAR-51 switch of the default agy HOME and recover the original Orca tabs. Use for an explicit global agy account switch and for the interactive steps reported by opena2a agy switch.
---

# agy global switch

Run the CLI on the local Orca host. Begin with a read-only preview for the requested target placeholder.

```sh
opena2a agy switch --to '<agy-free>' --plan --json
```

Confirm with Human which HOME scope is intended. Use `default-home` for the default CLI account. `all-agy` also concerns isolated sessions and their P3 routing. Refer to `P-agy-global-switch` for the version and observation requirements. This procedure uses a maintenance window in which operators stop starting affected agy processes.

Remove `--plan` to keep a foreground plan open. Refer to sessions using the returned anonymous tab references. Map those references through an approved local operator. Keep raw argv, paths, conversation IDs and rendered screen contents in the local verification environment.

Use `opena2a agy switch --plan-id <plan-id> --step status --json` for the current state and next steps. For `observe` session state, an authorized local operator checks the idle prompt, active turns and pending confirmations. A prompt with no active turn or pending confirmation can be idle alongside a background timer. Have rootorc record the current evidence with `--step check-idle --tab <tab-ref> --evidence idle|timer|stalled`. Wait for active turns to finish. Escalate a timeout, a changed binding or an unknown state to rootorc.

At checkpoint A, rootorc runs `opena2a agy switch --confirm <plan-id> --json` from the registered Orca coordinator terminal. Use `--step approve --action <action>` for each required account write and `--step revoke --action <action>` to revoke it. An expired or changed plan requires fresh inventory and approval.
