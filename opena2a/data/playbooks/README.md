# Maintaining runtime playbooks

The version ranges in the [playbook index](index.toml) record what each playbook was tested with. Tools try any installed version and check each step's real result. A run that cannot finish reports a `tool_failed` event, which a2aops repairs or escalates under `P-tool-failure`. After verifying a playbook's prerequisites, procedure, expected results and rollback on a new version in an isolated test environment, widen its recorded range. Add a repair to `P-tool-failure` and `opena2a/ops/repairs.py` together, bound to the failure code it fixes.
