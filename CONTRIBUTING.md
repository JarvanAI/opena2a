# Contributing to OpenA2A

Thank you for your interest in contributing to OpenA2A! This document details development guidelines, architectural constraints, test commands, and pull request workflows.

---

## Architecture & Design Principles

OpenA2A is intentionally engineered with minimal complexity and maximum transparency:

1. **Zero External Runtime Dependencies**:
   - The backend runs strictly on the Python 3 standard library (`http.server`, `urllib`, `json`, `subprocess`, `argparse`).
   - Do not add runtime third-party Python packages to `pyproject.toml`.
2. **Vanilla Native Frontend**:
   - The user interface is built with standard HTML5, CSS3, classic JavaScript scripts, and native SVG.
   - Do not introduce npm, bundlers (Webpack, Vite, Rollup), frontend frameworks (React, Vue), or external CDN stylesheets/scripts.
3. **Read-Only & Privacy-Centric**:
   - OpenA2A only reads registry configurations and fixtures; it never writes to AO registries, never dispatches tasks, and contains no telemetry or phone-home requests.
4. **Contract-Driven**:
   - All behavior must adhere to the explicit specifications under `docs/contracts/` (e.g. `agent-directory-v1.md`, `agent-graph-v1.1.md`, `agent-demo-preview-v1.2.md`).

---

## Local Development Setup

Clone the repository and prepare a virtual environment:

```bash
git clone https://github.com/JarvanAI/opena2a.git
cd opena2a
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
git config core.hooksPath .githooks
```

Verify your installation by running the demo:

```bash
opena2a --demo
```

---

## Running Verification Tests

Before submitting changes, all local automated checks must pass cleanly.

### 1. Python Backend Unit Tests

Run the full standard library test discovery suite:

```bash
python3 -m unittest discover -s tests -v
```

This verifies configuration validation, AO source execution and error handling, fixture parsing, host mapping, HTTP routes, cache coalescing, and loopback/LAN binding constraints.

### 2. Frontend Graph Model Tests

The frontend graph projection, grouping, filtering, and relation computation logic is covered by headless Node.js tests:

```bash
node --test tests/test_graph_model.cjs
```

This requires Node.js (v18+) and tests node selection, one-hop same-Task relation filtering, duplicate handling, group layout, and projection stability.

### 3. Isolated Wheel Packaging Check

Verify that the project packages correctly into an installable wheel without leaky files or missing assets:

```bash
python3 tests/check_package.py
```

> [!IMPORTANT]
> **Packaging Prerequisites**: `check_package.py` requires local installations of `pip`, `setuptools`, and `wheel` in your environment.
> The script executes completely offline (`--no-index --no-deps`) in a temporary directory:
> - Builds a clean wheel and asserts no test files or test-only fixtures are bundled (the demo snapshot is a product resource).
> - Creates an isolated temporary virtual environment and installs the wheel.
> - Runs `opena2a --help`.
> - Launches the installed HTTP server on an ephemeral port.
> - Validates HTTP `/api/directory` schema and verifies SHA-256 integrity of all served static web resources.

### 4. Optional Windows Edge Browser Acceptance

```bash
python3 tests/check_graph_browser.py
python3 tests/check_demo_browser.py
```

These checks require the shared Windows Agent Edge bridge and `remote-browser`; they are separate from portable CI. The demo check returns exit code 2 and records `not-executed` when the bridge is unavailable. It captures only its own tab, uses synthetic data, and never accesses a real AO registry.

The quota browser check uses a local Playwright installation with Chromium and a synthetic API fixture. Pass a directory as the first argument to save screenshots.

```bash
node tests/check_quota_browser.cjs
```

---

## Platform Scope

- **Linux**: Primary verified platform (Python 3.13 tested).
- **macOS**: Best-effort compatibility. Physical macOS AO environment verification is pending.
- **Windows**: Windows Edge browser verified; native Windows AO server execution is unverified (do not claim Windows-native AO support).

---

## Submitting Pull Requests

1. **Check Existing Issues**: Check existing issues or submit an issue using the [Bug Report](.github/ISSUE_TEMPLATE/bug_report.md) or [Feature Request](.github/ISSUE_TEMPLATE/feature_request.md) template.
2. **Keep Changes Minimal**: Avoid large, sweeping refactors. Keep pull requests focused on a single issue or capability.
3. **Add Tests**: Accompany bug fixes or additions with corresponding unit tests in `tests/`.
4. **Documentation**: Update user-facing documentation (`README.md`, `README.zh-CN.md`, `docs/`) and `CHANGELOG.md` when introducing user-facing behavioral changes.
