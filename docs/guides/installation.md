# Install OpenA2A

For guided agent-driven onboarding across Linux, macOS, and Windows (including MCP registration and `opena2a-subagent`), use [skills/opena2a-install/SKILL.md](../../skills/opena2a-install/SKILL.md).

Use a built wheel or a source checkout. The installers install OpenA2A for the
current user and reuse compatible tools they find. Run
`opena2a setup --probe --json` to see the tool inventory and the local config
and data directories.

| Dependency | When you need it |
| --- | --- |
| Python 3.11 or newer | Required. uv can supply a managed Python. The local virtual environment route requires Python's `venv` module. |
| Orca | Optional for orchestration, dispatch, and agent mail. Core routing, Web, and MCP run without Orca. |
| agentsview | Optional for local session search and usage data. |
| Agent CLIs and switching tools | Claude Code, Codex, Antigravity, Grok, DSH, and supported switching tools are optional. Setup reports installed tools it can reuse. |
| Tk | Used by the desktop Setup Wizard. The wizard can run in terminal mode without Tk. |

## Linux

From a source checkout, pass a wheel path or use `--source .`.

```bash
bash packaging/linux/install.sh --wheel ./dist/opena2a-0.2.0a1-py3-none-any.whl --non-interactive
```

The script selects uv, pipx, or a virtual environment under
`~/.local/share/opena2a/venv` (under `$XDG_DATA_HOME/opena2a/venv` if set).
It prints the installed executable path. Add its parent directory to your shell
`PATH` if needed. For a direct uv installation, run the same setup command
after installing the package.

```bash
uv tool install --python '>=3.11' ./dist/opena2a-0.2.0a1-py3-none-any.whl
opena2a setup --apply --non-interactive
```

Add `--register-mcp` to configure supported MCP clients. Add
`--install-service` to prepare the user services and follow the activation
steps in the setup output. The install script's `--dry-run` prints the package
and setup commands without running them.

## Windows

Double-click `OpenA2A-Setup-<version>.exe` to install from the bundled wheel.
The installer can use uv or an existing Python 3.11+ installation. On the final
page, select **Launch the OpenA2A Setup Wizard**. You can reopen it from the
Start Menu. The wizard displays detected tools, lets you select configuration,
MCP, background services, and a migration bundle, then shows setup results.
Its Web button opens the local UI at `http://127.0.0.1:8765/` when the Web
service is running.

Use `/VERYSILENT /SUPPRESSMSGBOXES /NORESTART` for unattended installation with
the default configuration. From PowerShell 5.1 or newer, choose your own
options with the installer script.

```powershell
.\packaging\windows\install.ps1 -WheelPath .\dist\opena2a-0.2.0a1-py3-none-any.whl -NonInteractive -RegisterMcp
```

Use `-SourcePath .` for a source checkout. Omit `-NonInteractive` or pass
`-Gui` to launch the wizard. The script also accepts `-InstallService`,
`-BundlePath`, and `-DryRun`. With `-InstallService`, follow the setup output
to register the scheduled tasks for your Windows login. The script adds
the executable directory to your user PATH for new terminals. From the
installed Python environment, agents can run the wizard controller directly.

```powershell
python -m opena2a.installer_ui --cli --non-interactive --dry-run --json
```

To build the GUI installer with [Inno Setup 6](https://jrsoftware.org/isinfo.php),
run from the repository root with a built wheel in `dist`.

```powershell
$wheel = (Resolve-Path .\dist\opena2a-0.2.0a1-py3-none-any.whl).Path
ISCC.exe /DAppVersion=0.2.0a1 "/DWheelPath=$wheel" .\packaging\windows\opena2a.iss
```

## macOS preview

From the checkout, run the macOS installer with a wheel or `--source .`.

```bash
bash packaging/macos/install.sh --source . --non-interactive --install-service
```

To start the services in your current login, use the `launchctl bootstrap`
commands reported by setup. For automatic startup at future logins, place the
generated plists in `~/Library/LaunchAgents` before bootstrapping and use those
paths in the reported commands.

The wheel also ships reusable LaunchAgent templates under
`opena2a/data/launchd/`. For a manual installation, copy the two plists into
`~/Library/LaunchAgents`, replace `__OPENA2A_EXECUTABLE__` with the absolute
path printed by the install script, and replace
`__OPENA2A_DIRECTORY_CONFIG__` in the Web plist with the absolute path to
`ao-directory.json` in the config directory reported by the probe. From a
logged-in macOS terminal, load the templates you configured.

```bash
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/ai.jarvan.opena2a.daemon.plist"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/ai.jarvan.opena2a.web.plist"
```

## Move to a new machine

Export from the old machine, then copy the archive to the new machine.

```bash
opena2a bundle export --out ./opena2a-migration.zip
```

On the new machine, install OpenA2A and preview the import before applying it.
Bundle import preserves existing files by default. For a fresh setup with a
bundle, select it in the Setup Wizard or use the Windows script's
`-BundlePath` option.

```bash
opena2a bundle import --from ./opena2a-migration.zip
opena2a bundle import --from ./opena2a-migration.zip --apply
```

Sign in to your agent clients on the new machine and run the setup probe
there. The archive carries portable settings and selected decision records.
Runtime state, local registry data, and credentials stay on the old machine.
