# Maintaining runtime playbooks

After upgrading a tool named in the [playbook index](index.toml), validate every affected playbook against the new version before raising its supported version range. Use an isolated test environment to verify each playbook's prerequisites, procedure, expected results, and rollback. Once acceptance passes, update the range in `index.toml` to cover the verified version. An unverified version stays outside the supported range and can trigger `playbook_review_required`.
