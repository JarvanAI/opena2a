---
name: opena2a-install
description: >-
  Install, configure, and verify OpenA2A (CLI, WebUI, MCP server, shared skills,
  and optional cross-CLI `opena2a-subagent` delegation) on Linux, macOS, or
  Windows from JarvanAI/opena2a. Use when asked to install OpenA2A on a machine
  or help a user onboard OpenA2A from this repository or URL.
---

# Install OpenA2A

Follow these steps in order. Ask the user for confirmation **only** before installing system-wide tools (`uv`, Python, Node.js), changing system settings, or restarting desktop applications they are actively using.

## 1. Probe the local environment

Check OS, tools, and existing agent CLIs before modifying anything:
- Required for core OpenA2A: `git`, `python3` >= 3.11 or `uv` (which can fetch Python 3.11+).
- Optional for `opena2a-subagent` (cross-CLI delegation without Orca): `node` >= 20.6.
- Optional agent CLIs & tools: `codex`, `claude`, `agy`, `cursor-agent`, `grok`, `opencode`, `dsh`, `orca` / `orca-ide`.

If `uv` and Python >= 3.11 are both missing, ask the user whether to install `uv` (`https://astral.sh/uv/install.sh` on POSIX or `https://astral.sh/uv/install.ps1` on Windows). If `node` < 20.6 is missing, inform the user that core OpenA2A installs normally while `opena2a-subagent` requires Node.js >= 20.6.

## 2. Fetch the repo and install the CLI

Keep a local checkout so both the package and its `skills/` stay updatable:
- **Linux / macOS**:
  ```sh
  SRC="${XDG_DATA_HOME:-$HOME/.local/share}/opena2a/src"
  if [ -d "$SRC/.git" ]; then
    git -C "$SRC" pull --ff-only
  else
    git clone https://github.com/JarvanAI/opena2a.git "$SRC"
  fi
  ```
- **Windows (PowerShell)**:
  ```powershell
  $Src = Join-Path $env:LOCALAPPDATA 'opena2a\src'
  if (Test-Path (Join-Path $Src '.git')) {
    git -C $Src pull --ff-only
  } else {
    git clone https://github.com/JarvanAI/opena2a.git $Src
  }
  ```

Install OpenA2A for the current user:
- With `uv` (preferred):
  ```sh
  uv tool install --python '>=3.11' --force "$SRC"
  ```
- Without `uv`: run the matching script from `$SRC`:
  - Linux: `bash packaging/linux/install.sh --source .`
  - macOS: `bash packaging/macos/install.sh --source .`
  - Windows: `.\packaging\windows\install.ps1 -SourcePath .`

Verify `opena2a --help` succeeds and check that `opena2a`'s `bin` directory (`uv tool dir --bin` or `~/.local/bin`) is on `PATH`.

## 3. Initialize config, register MCP, and link skills

1. Run a read-only probe first:
   ```sh
   opena2a setup --probe
   ```
2. Apply starter config and register MCP servers in detected clients (`--with-subagent` enables cross-CLI delegation when Node >= 20.6 is present; setup backs up modified client configs automatically):
   ```sh
   opena2a setup --apply --non-interactive --register-mcp --with-subagent
   ```
   *(If only core OpenA2A is wanted or Node < 20.6 is absent, drop `--with-subagent` or let setup skip it cleanly.)*
3. Link the bundled skills (`opena2a`, `opena2a-subagent`, `strategy-review`) from `$SRC/skills/` into the local shared skills directory (`~/.agents/skills/` on POSIX, or client-specific `~/.claude/skills/`, `~/.codex/skills/` on Windows/clients that require per-client directories):
   ```sh
   mkdir -p ~/.agents/skills
   for s in opena2a opena2a-subagent strategy-review; do
     ln -sfn "$SRC/skills/$s" "$HOME/.agents/skills/$s"
   done
   ```
   On Windows PowerShell (symlink or directory junction / copy if symlinks lack Developer Mode):
   ```powershell
   New-Item -ItemType Directory -Force -Path "$env:USERPROFILE\.agents\skills" | Out-Null
   foreach ($s in @('opena2a', 'opena2a-subagent', 'strategy-review')) {
     $dst = Join-Path "$env:USERPROFILE\.agents\skills" $s
     if (-not (Test-Path $dst)) { Copy-Item -Recurse (Join-Path $Src "skills\$s") $dst }
   }
   ```

## 4. Tailor `accounts.toml` to the user's real tools

`opena2a setup --apply` creates `accounts.toml` (`~/.config/opena2a/accounts.toml` with mode `0600` on POSIX; `%APPDATA%\opena2a\accounts.toml` on Windows) from [accounts.example.toml](../../opena2a/data/accounts.example.toml).
- Ask which AI CLIs/subscriptions the user actively uses (`codex`, `claude`, `agy`, `cursor-agent`, `grok`, `opencode`, `dsh`).
- Back up `accounts.toml` first, then replace the sample entries so only the user's actual accounts remain (preserve `0600` permissions on POSIX; never store raw secrets, emails, or tokens in `accounts.toml`—keep placeholder IDs such as `<codex-plus>` or `<claude-pro>`). If Orca and account-switch tools (`codex-auth`, `agy-auth`) are not installed, `opena2a-subagent` MCP and `opena2a models list` still work standalone without quota-backed `recommend` routes.
- Optional background WebUI & daemon: if the user wants `http://127.0.0.1:8765` and quota refresh running as a login service, run:
  ```sh
  opena2a setup --apply --non-interactive --no-init-config --install-service
  ```
  Then print or run the exact `systemctl --user` / `launchctl` / `register-tasks.ps1` activation steps returned by `setup`.

## 5. Verify and hand back

Run live checks (skipping any optional tool the user does not have):
```sh
opena2a --demo   # quick standalone WebUI check (Ctrl-C after confirming, optional)
opena2a models inventory
opena2a subagent doctor --check   # when Node >= 20.6 and subagent MCP was registered
opena2a recommend --role suborc --task design --brief
```

**Done when**:
- `opena2a --help` and `opena2a models inventory` succeed cleanly.
- `opena2a setup --probe --json` shows expected config files and MCP registrations.
- If `opena2a-subagent` was installed, `opena2a subagent doctor --check` reports ready targets.
- You explicitly tell the user which files/services were created or modified, and remind them to **restart desktop clients** (Codex Desktop, Claude Desktop, Cursor, Antigravity) so newly added MCP servers take effect.
