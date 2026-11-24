# Strategy rule self-review

1. Check the staged rule diff for changed or removed `confirm_with_human` protections. Bring changes to protected rules and their premises to Human for confirmation.
2. Verify the intended primary and fallback model and effort for each affected role and task. Check tier limits and plan exclusions for eligible and ineligible accounts.
3. Run `opena2a strategy check --rules <staged-rules>`. If the change includes a corresponding expectations update, add `--expectations <staged-expectations>` and check that the expectations express the approved rules.
4. When reviewing an Orca Run, run `opena2a strategy check --run <run-id> --json` and verify that `dispatch_recorded` passes.
5. Capture a preview with `opena2a strategy snapshot --label review --rules <staged-rules>` using the same expectations, then inspect `opena2a strategy diff --from <baseline> --to <preview>` before applying. To record a completed manual review, run `opena2a strategy review --mark-reviewed --from <baseline> --to <reviewed-snapshot>` for the exact saved pair. Use `opena2a strategy confirm --snapshot <effective-snapshot>` after Human confirmation and a passing effective check.
