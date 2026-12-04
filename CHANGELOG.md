# Changelog

All notable changes to OpenA2A will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added
- Quota exhaustion timelines, recent usage charts, and a pool summary in the Web UI, plus an exhaustion column in the compact quota CLI.

### Changed
- `session continue` prints compacted sessions the way the source agent resumes them. The output holds every user message, the latest compaction summary in place of the assistant replies it restates, and the whole dialogue after it. Replies the provider kept verbatim at that compaction stay. `--full` prints the earlier replies too. When the latest summary is unreadable (a Codex remote summary, a missing Grok checkpoint), every reply is kept. A 9-compaction Claude session drops from about 141k to 24k tokens.

### Fixed
- `session inspect` / `session read` and the unanchored rootorc takeover now read compacted Claude sessions. Before, they stopped at the latest `compact_boundary` and dropped its summary, and a session with several compactions failed with `ambiguous_branch`. They now select like `session continue`; `--history full` keeps the earlier replies. Reader version 5, so selection IDs from version 4 no longer match.
- `session continue` reads compacted sessions across every compaction (JAR-75):
  - **Claude Code**: follows `compact_boundary` → `logicalParentUuid`, so turns before a compaction are kept.
  - **Codex**: reads `compacted` records, including messages that exist only in `replacement_history`.
  - **Grok**: rebuilds the dialogue from `updates.jsonl` rather than the post-compaction `chat_history.jsonl`.
  - **All three**: only the latest compaction summary is printed, labelled `[compaction summary]`, and the header reports `compactions=N`. A Codex remote summary is encrypted, so a note stands in its place.
  - **Claude skill bodies** and other `isMeta` user records are now dropped, the same rule the branch reader already used.
  - **`session distill`** takes decisions, evidence, and open tasks from the original turns only. The compaction summary restates them and is no longer mined.

## [0.2.0a1] - 2026-10-05 (Candidate Preview)

### Added
- **Standalone Zero-AO Demo Mode**: Introduced `--demo` CLI flag enabling instant local evaluation without requiring an Arborist-Orca (AO) installation, model keys, or external backend services.
- **CLI Mode Mutual Exclusion**: Enforced strict mutual exclusion between `--demo` and `--config`; `--demo` is prohibited from reading user configurations, invoking subprocesses, or scanning directories.
- **Packaged Synthetic Fixture**: Added synthetic snapshot dataset containing 12 agents across 3 projects with explicit same-task co-assignments and persistent UI demo banner.
- **Initial Open Source Assets**:
  - Full standard MIT License (&copy; 2026 JarvanAI).
  - English README homepage (`README.md`) with cross-linked Chinese README (`README.zh-CN.md`).
  - Contribution guidelines (`CONTRIBUTING.md`) covering unit tests, Node.js model tests, and offline wheel package checks.
  - GitHub issue templates for bug reports and feature requests (`.github/ISSUE_TEMPLATE/`).
  - Candidate release notes (`docs/release-notes.md`).

### Fixed
- Numeric IPv4 server binds avoid unnecessary reverse DNS, which can delay local startup on macOS or hosts with slow name resolution.

### Changed
- Clarified relationship line semantics: lines represent undirected co-membership in the exact same Task assignment key; they do not indicate past/present messaging, execution order, dependency, or online presence.
- Explicitly documented platform verification boundaries: Linux verified on Python 3.13; macOS best-effort pending physical AO acceptance; Windows native AO execution unverified.
- Documented Web UI language status: interface is currently localized in Chinese (`zh-CN`).

### Current Limitations
- Preview candidate only; repository remains private and package is not published on PyPI.
- Browser test run and updated 12–16 agent demo screenshot pending restoration of the Windows Edge test environment.

---

## [0.1.0] - 2026-10-02

### Added
- **Product V1 (Local Agent Directory)**:
  - Read-only ingestion of local Arborist-Orca (AO) registry sources via configured authority, profile, and host mapping.
  - Multi-source aggregation and stale/failed detection without reporting false zeros.
  - Read-only HTTP `/api/directory` endpoint with 5-second coalesced request caching.
- **Product V1.1 (Agent Relationship Graph)**:
  - Native browser SVG visualization grouping agents by registered directory, Project, or Run.
  - Focused one-hop relationship inspection for agents sharing identical Task assignments.
  - Multi-field keyword search and status filters shared across list and graph views.
  - Responsive narrow-screen layout and keyboard navigation.
- **Verification Harnesses**:
  - Standard library Python unit test discovery suite (`tests/test_directory.py`, `tests/test_server.py`).
  - Headless Node.js graph model tests (`tests/test_graph_model.cjs`).
  - Offline wheel build and isolated temporary virtual environment validation (`tests/check_package.py`).
  - Windows Edge browser automated acceptance suite (`tests/check_graph_browser.py`).
