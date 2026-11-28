# P-agy-auth-repair

Tested with agy 1.5.13 and Orca 1.4.263 and a locally verified revision of
`repair_agy_access.py`. Other versions are tried, not refused: each step checks its real result. Stop for rootorc review if the script
revision, the proxy dependency structure or an account binding is unknown.

## Preconditions and procedure

- Confirm the proxy configuration, the `agy可用出口` group, candidate
  subscriptions and their dependency structure. Resolve the script through
  private configuration and compare it with the accepted revision.
- Advise rootorc to run the script with `--route` for failed token exchange,
  missing login or expired credentials. For a valid token or confirmed region
  restriction, advise the script without arguments only if the probe
  identity matches the event. Refer ambiguous isolated profiles to rootorc.
- The script owns any proxy updates and reload. The service records advice.
- For a verified live 401 in a Dispatch tab, use Orca mail first. Count
  attempts against the same tab across rebinds and daemon restarts. At most
  three claims are available per tab. Protected Human and rootorc tabs get
  notifications. Exited, waiting or unverified sessions require review.
- An eligibility check ending in `loadCodeAssist: EOF` is a separate startup
  failure. Check the route and refer restart to rootorc. Use the 401 budget
  only for a confirmed 401.

## Verification

Code 0 indicates an available route. Read the script's latency summary.
If the originally failed operation has retry budget, retry that operation
at most once and check its result. The three-attempt mail limit still applies.

Codes 1 to 5 indicate route or command failure, region probe failure, cooldown,
authentication unavailable and exhausted quota, respectively. Keep an
unknown exit and a timeout separate. Stop the repair and inform rootorc.
Authentication failure is recorded and reported. Recommendation eligibility
continues to follow the existing quota and routing rules.

## Rollback

Use the script's own rollback. If that fails, rootorc uses the verified local
proxy recovery procedure. Record the verified outcome while other work proceeds.
