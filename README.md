# OpenA2A

[简体中文](README.zh-CN.md)

**Local AI Agent roster and relationship map WebUI — read-only, zero runtime dependencies, no model token consumption.**

> [!NOTE]
> The WebUI is currently in Chinese (`zh-CN`); this README is available in English and Chinese.

OpenA2A visualizes registered agents across projects, runs, and working directories on your local machine, allowing you to trace explicit co-assignments to the same task. It runs entirely on the Python standard library with vanilla browser JavaScript and SVG — no frontend build step, no npm/CDN dependencies, and no runtime LLM calls.

Vision: Turn your computer into an Agent OS with one sentence. OpenA2A includes a read-only roster and relationship map and a local routing CLI.

---

## Agent Relationship Graph

![OpenA2A Agent Relationship Graph](docs/assets/agent-graph-desktop.png)

> [!NOTE]
> **Screenshot Context**: The image above shows an actual Windows Edge browser acceptance capture using a **100-Agent synthetic stress-test dataset**. When an agent is focused, one-hop explicit relations sharing the exact same Task assignment are rendered. Thin solid lines represent co-membership in the same Task key; they are undirected and **do not indicate communication, supervision, dependency, or online presence**.
>
> A fresh standalone-demo screenshot is pending restoration of the Agent Edge browser bridge.

<details>
<summary>View narrow-screen (mobile) layout screenshot</summary>

<img src="docs/assets/agent-graph-mobile.png" alt="OpenA2A narrow-screen relationship map: canvas with agent details below" width="390">

</details>

---

## Try the standalone demo

Try OpenA2A immediately without an Arborist-Orca (AO) installation, model API keys, or external services.

```bash
git clone https://github.com/JarvanAI/opena2a.git
cd opena2a
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
opena2a --demo
```

Then open `http://127.0.0.1:8765` in your browser.

- **Zero configuration**: Runs from a bundled synthetic snapshot fixture (3 Projects, 12 synthetic agents, persistent synthetic demo indicator).
- **Mutually exclusive CLI**: `--demo` and `--config` cannot be used together. `--demo` never accesses local AO configurations or processes.
- **Offline runtime**: Installing the package may download standard build tools (pip/wheel) if wheels are not cached, but the running service requires no external network access or backend services.

---

## Live AO Directory Setup

To inspect your real Arborist-Orca (AO) registry:

1. Copy the example configuration template:
   ```bash
   cp examples/ao-directory.config.json config.json
   ```
2. Edit `config.json` to replace placeholder fields (`my-authority`, `profile_id`, `current_host_id`, and `host_map`) with your actual AO authority and machine configuration (see [Configuration Guide](docs/usage.md)).
3. Launch with the explicit config path:
   ```bash
   opena2a --config config.json
   ```

*Default address*: `http://127.0.0.1:8765`. To allow trusted local network access, specify `--host 0.0.0.0` (note: the server has no authentication; use only on trusted networks).

---

## Scope & Semantics

| Capability | Current Product Behavior |
| --- | --- |
| **Directory & Grouping** | Group agents by registered directory, Project, or Run. Combined multi-field search and filtering across list and graph views. |
| **Identity & Provenance** | Displays full registration identity, host mapping status, Run/Task keys, source provenance, and stale/failed detection. |
| **Relationship Semantics** | Focus an agent to view explicit one-hop relations sharing the exact same Task key. Lines are undirected co-membership lines; they **do not imply messaging, sequence, dependency, or online status**. |
| **State Persistence** | Zoom, pan, and fit-to-canvas controls. Automatic 5-second polling preserves your active selection, zoom level, and viewport. |
| **Zero Runtime Bloat** | Standard library HTTP server, zero npm dependencies, zero CDN requests, zero runtime LLM calls. |

### What OpenA2A Is NOT (Current Limitations)

- **WebUI scope**: The directory displays registered agents and their relationships. Confirmed dispatches use the shared Orca Skill.
- **No Online Presence Detection**: "Registered" reflects metadata in the source registry, not active process state or network availability.
- **No Communication DAG**: It does not trace message exchanges, approval handoffs, or directional execution order. Task DAG visualization is planned for Product V2.

---

## Local routing in Orca

Use `~/.config/opena2a/accounts.toml` with file mode `0600`, account placeholders and local mappings. Recommendations use the existing model inventory, AA snapshot, labels and quota cache. The CLI records each recommendation in the local SQLite database. [Example configuration](opena2a/data/accounts.example.toml)

```sh
opena2a recommend --role suborc --task design --json
opena2a report --route-id '<route-id>' --candidate-id '<candidate-id>' --phase start
opena2a report --route-id '<route-id>' --candidate-id '<candidate-id>' --phase finish --status completed
```

Record start before dispatch and finish after it settles. If launch fails or you abandon it after recording start, report finish with `--status cancelled`. Each new phase refreshes stale quota sources once by default. Add `--cached` to use the existing readings. A paired worker has its own candidate ID and reports.

On Linux, launching from the Skill requires `orca-ide` on PATH or `ORCA_CLI_COMMAND` set to the intended Orca executable. The script checks the activation cache for Codex and default-HOME agy. To confirm the account before launching, run the start report without `--cached` to refresh stale sources, or run `opena2a quota refresh` first if the account may have changed since the latest observation.

Install OpenA2A with Python 3.11 or newer. Run the launch script with the Python interpreter that has OpenA2A installed. From the repository root, link the shared Skill into your agents' Skills directory. Move any existing copied Skill to the trash before creating the link. [OpenA2A Skill](skills/opena2a/SKILL.md)

```sh
mkdir -p ~/.agents/skills
ln -s "$PWD/skills/opena2a" ~/.agents/skills/opena2a
```

---

## Platform Support

- **Linux**: Python 3.10 and 3.13 pass unit/HTTP, graph-model, and installed-wheel checks in CI.
- **macOS**: The same Python 3.10/3.13 checks pass on macOS CI. Integration with a real AO installation on a user’s Mac remains unverified.
- **Windows**: Windows Edge browser verified; native Windows AO server execution is unverified (no Windows-native AO support is claimed).

---

[CI evidence](https://github.com/JarvanAI/opena2a/actions/runs/37330775883) · [Verification scope](docs/verification/V1.2-open-source-preview-results.md)

## Roadmap

- **Product V1 (Implemented)**: Local Agent Directory WebUI (read-only AO authority/profile ingestion).
- **Product V1.1 (Implemented)**: Native SVG Agent Relationship Graph with same-task co-assignment inspection.
- **Product V1.2 (Current Preview Candidate `0.2.0a1`)**: Zero-AO `--demo` mode, synthetic snapshot showcase, open source release preparation.
- **Product V2 (Planned)**: Task Execution DAG WebUI with node statuses and agent assignment views.
- **Research & Future Reserves**: Long-term remote communication and mailbox RFCs are preserved as reference designs in `docs/rfcs/0001-opena2a.md`.

---

## Contributing & Development

Contributions and bug reports are welcome! Please review:
- [CONTRIBUTING.md](CONTRIBUTING.md) for local test commands (`unittest`, Node.js model tests, offline wheel packaging check) and code standards.
- [Issue Templates](.github/ISSUE_TEMPLATE/) for bug reports and feature requests.

---

## Release Status & License

This repository is currently a private preview candidate (`0.2.0a1`) and is not yet published on PyPI.

OpenA2A is licensed under the [MIT License](LICENSE) &copy; 2026 JarvanAI.
