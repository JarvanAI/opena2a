"""Discover local tools and prepare private OpenA2A configuration."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import date, time
import json
import os
from pathlib import Path, PureWindowsPath
import plistlib
import posixpath
import re
import shlex
import shutil
import sys
import tomllib

from ._setup_files import backup_private, directory_template, json_bytes, load_json, write_private
from .paths import config_dir, data_dir, use_path_home
from .runner import is_gnome_orca, run_command
from .subagent.runtime import node_path, node_version, node_version_ok, tool_path_dirs


_DATA = Path(__file__).parent / 'data'
_CONFIG_FILES = (
    'accounts.toml', 'ao-directory.json', 'daemon.toml',
    'strategy-expectations.toml', 'purchase-prices.toml',
)
_TOOLS = {
    'python': ('required', 'Runs OpenA2A. Requires Python 3.11 or newer.'),
    'uv': ('optional', 'Installs and updates the OpenA2A CLI.'),
    'node': ('optional', 'Runs opena2a subagent no-Orca cross-CLI delegation (requires Node.js >= 20.6).'),
    'orca': ('orchestration', 'Enables Orca dispatch and agent mail. Routing, quota, cost, session, MCP, '
                              'and web features still work standalone without Orca.'),
    'agentsview': ('optional', 'Provides session search and usage and cost observations.'),
    'claude': ('optional', 'Runs Claude Code agent sessions.'),
    'codex': ('optional', 'Runs Codex agent sessions.'),
    'agy': ('optional', 'Runs Antigravity agent sessions.'),
    'grok': ('optional', 'Runs Grok agent sessions.'),
    'cursor-agent': ('optional', 'Runs Cursor agent sessions.'),
    'dsh': ('optional', 'Runs DSH agent sessions.'),
    'codex-auth': ('optional', 'Inspects and switches Codex accounts.'),
    'agy-auth': ('optional', 'Inspects and switches Antigravity accounts.'),
    'grok-switch': ('optional', 'Inspects and switches Grok accounts.'),
    'agyw': ('linux_only', 'Launches isolated Antigravity sessions on Linux.'),
}


class SetupError(Exception):
    """A setup diagnostic safe to show without exposing client configuration."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _mcp_paths(home: Path, platform=sys.platform):
    # Also include isolated homes whose config directory exists before their first MCP registration.
    agy_dirs = sorted((home / '.agyw' / 'homes').glob('*/.gemini/config'))
    paths = {
        'claude': [home / '.claude.json'],
        'codex': [home / '.codex' / 'config.toml'],
        'grok': [home / '.grok' / 'config.toml'],
        'antigravity': [home / '.gemini' / 'config' / 'mcp_config.json',
                        *(path / 'mcp_config.json' for path in agy_dirs)],
    }
    if platform == 'darwin':
        desktop = home / 'Library' / 'Application Support'
    elif platform == 'win32':
        desktop = Path(os.environ.get('APPDATA') or home / 'AppData' / 'Roaming')
    else:
        return paths
    paths['claude_desktop'] = [desktop / 'Claude' / 'claude_desktop_config.json']
    return paths


def _executable_path(path, platform):
    if platform == 'win32' and PureWindowsPath(path).is_absolute():
        return os.fspath(path)
    if platform != 'win32' and posixpath.isabs(path):
        return posixpath.abspath(path)
    return os.path.abspath(path)


def probe_environment(*, which=shutil.which, runner=run_command, home=None, platform=sys.platform):
    """Locate local tools and configs, with a bounded Node.js version check."""
    user_home = Path(home) if home is not None else Path.home()
    with use_path_home(user_home) if home is not None else nullcontext():
        config, data = config_dir().absolute(), data_dir().absolute()

    tools = {}
    for name, (tier, impact) in _TOOLS.items():
        if name == 'python':
            path = sys.executable
        elif name == 'node':
            path = node_path(which, home=user_home, platform=platform)
        elif name == 'orca':
            path = which('orca-ide') or which(str(user_home / '.config' / 'orca' / 'cli' / 'bin' / 'orca-ide'))
            path = path or which('orca')
            if path and platform.startswith('linux') and is_gnome_orca(path):
                path = None
        else:
            path = which(name)
        tools[name] = {
            'tier': tier,
            'installed': bool(path),
            'path': _executable_path(path, platform) if path else None,
            'reusable': bool(path),
            'impact': impact,
        }
    tools['python']['version'] = '.'.join(map(str, sys.version_info[:3]))
    version = node_version(tools['node']['path'], runner) if tools['node']['path'] else None
    tools['node'].update(version=version, reusable=node_version_ok(version))

    return {
        'mode': 'probe',
        'platform': platform,
        'tools': tools,
        'config_dir': str(config),
        'config_dir_exists': config.is_dir(),
        'data_dir': str(data),
        'data_dir_exists': data.is_dir(),
        'config_files': {name: str(config / name) for name in _CONFIG_FILES if (config / name).is_file()},
        'mcp_configs': {name: [str(path) for path in paths if path.is_file()]
                        for name, paths in _mcp_paths(user_home, platform).items()},
    }


def _toml_string(value):
    return json.dumps(value, ensure_ascii=False).replace('\x7f', r'\u007f')


def _toml_key(value):
    return value if re.fullmatch(r'[A-Za-z0-9_-]+', value) else _toml_string(value)


def _toml_value(value):
    if isinstance(value, str):
        return _toml_string(value)
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, list):
        return '[' + ', '.join(map(_toml_value, value)) + ']'
    if isinstance(value, dict):
        return '{' + ', '.join(f'{_toml_string(key)} = {_toml_value(item)}' for key, item in value.items()) + '}'
    if isinstance(value, (date, time)):
        return value.isoformat()
    return repr(value)


def _environment_toml(probe):
    lines = [f'platform = {_toml_string(probe["platform"])}']
    for name, tool in probe['tools'].items():
        lines.extend(('', f'[tools.{name}]'))
        lines.extend(f'{key} = {_toml_value(value)}' for key, value in tool.items() if value is not None)
    return ('\n'.join(lines) + '\n').encode('utf-8')


def _toml_mcp_edit(text, config, server_name, registration):
    newline = '\r\n' if '\r\n' in text else '\n'
    sections = {}
    if registration is not None:
        header = f'mcp_servers.{_toml_key(server_name)}'
        values = dict(registration)
        env = values.pop('env', None)
        sections['root'] = (f'[{header}]' + newline +
                            ''.join(f'{_toml_key(key)} = {_toml_value(value)}{newline}'
                                    for key, value in values.items()))
        if isinstance(env, dict):
            sections['env'] = (f'[{header}.env]' + newline +
                               ''.join(f'{_toml_key(key)} = {_toml_value(value)}{newline}'
                                       for key, value in env.items()))
        elif env is not None:
            sections['root'] += f'env = {_toml_value(env)}{newline}'

    headers = []
    for match in re.finditer(r'^[ \t]*\[[^\r\n]*', text, re.MULTILINE):
        try:
            header_config = tomllib.loads(match[0])
            # A header-shaped line inside a multi-line value is part of that value.
            tomllib.loads(text[:match.start()])
        except tomllib.TOMLDecodeError:
            continue
        server_table = header_config.get('mcp_servers', {})
        kind = None
        if isinstance(server_table, dict) and server_name in server_table:
            table = server_table[server_name]
            kind = 'root' if table == {} else 'env' if table == {'env': {}} else 'nested'
        headers.append((match.start(), kind))

    parts = []
    cursor = 0
    for index, (start, kind) in enumerate(headers):
        if kind is None:
            continue
        end = headers[index + 1][0] if index + 1 < len(headers) else len(text)
        parts.append(text[cursor:start])
        parts.append(sections.pop(kind, ''))
        # Keep comments, including those which introduce the following table.
        parts.extend(line for line in text[start:end].splitlines(keepends=True)[1:]
                     if not line.strip() or line.lstrip().startswith('#'))
        cursor = end
    parts.append(text[cursor:])
    candidate = ''.join(parts)
    if sections:
        separator = (newline if candidate.endswith('\n') else newline * 2) if candidate else ''
        candidate += separator + newline.join(sections.values())
    try:
        parsed = tomllib.loads(candidate)
        if parsed == config:
            return candidate
    except tomllib.TOMLDecodeError:
        pass

    # An inline root table cannot be extended or removed with table headers.
    root = text[:headers[0][0]] if headers else text
    if not re.search(r"""^[ \t]*(?:mcp_servers|"mcp_servers"|'mcp_servers')[ \t]*=[ \t]*\{""",
                     root, re.MULTILINE):
        raise ValueError
    candidate = ''.join(f'{_toml_string(key)} = {_toml_value(value)}{newline}' for key, value in config.items())
    tomllib.loads(candidate)
    return candidate


def _edit_mcp(path, original, server_name, updates):
    is_toml = path.suffix == '.toml'
    key = 'mcp_servers' if is_toml else 'mcpServers'
    try:
        if is_toml:
            text = original.decode('utf-8') if original is not None else ''
            config = tomllib.loads(text)
        else:
            text = original.decode('utf-8').strip() if original is not None else ''
            config = load_json(text) if text else {}
        if not isinstance(config, dict):
            raise ValueError
        servers = config.setdefault(key, {})
        if not isinstance(servers, dict):
            raise ValueError
        registration = None
        if updates is None:
            if server_name not in servers:
                return None
            del servers[server_name]
        else:
            existing = servers.get(server_name, {})
            if not isinstance(existing, dict):
                raise ValueError
            registration = {**existing, **updates}
            if isinstance(existing.get('env'), dict) and isinstance(updates.get('env'), dict):
                registration['env'] = {**existing['env'], **updates['env']}
            if registration == existing:
                return None
            servers[server_name] = registration
        if is_toml:
            return _toml_mcp_edit(text, config, server_name, registration).encode('utf-8')
        return json_bytes(config)
    except (ValueError, RecursionError, OverflowError):
        raise SetupError('mcp_config_invalid') from None


def _mcp_registration(path, original, command, *, server_name='opena2a', env=None, extra_toml=None):
    updates = {'command': command[0], 'args': command[1:]}
    if env is not None:
        updates['env'] = env
    if path.suffix == '.toml' and extra_toml:
        updates.update(extra_toml)
    return _edit_mcp(path, original, server_name, updates)


def _mcp_unregistration(path, original, *, server_name):
    return _edit_mcp(path, original, server_name, None)


def _gui_safe_path(home, platform, node):
    current = [item for item in os.environ.get('PATH', '').split(os.pathsep) if item]
    extra = [str(directory) for directory in tool_path_dirs(home, platform) if directory.is_dir()]
    node_dir = (PureWindowsPath(node).parent
                if platform == 'win32' and PureWindowsPath(node).is_absolute() else Path(node).parent)
    return os.pathsep.join(dict.fromkeys([str(node_dir), *current, *extra]))


def _unit_arg(value):
    return _toml_string(value.replace('%', '%%'))


def _ps_literal(value):
    return "'" + value.replace("'", "''") + "'"


def _ps_array(values):
    return '@(' + ', '.join(map(_ps_literal, values)) + ')'


def _windows_scripts(command, web, environment):
    daemon_cmd = [*command, 'daemon']
    daemon_exe = _ps_literal(daemon_cmd[0])
    daemon_args = _ps_array(daemon_cmd[1:])
    web_exe = _ps_literal(web[0])
    web_args = _ps_array(web[1:])
    assignments = '\n'.join(f'$env:{key} = {_ps_literal(value)}' for key, value in environment.items())
    launch = f"""param([ValidateSet('All', 'Daemon', 'Web')][string]$Mode = 'All')
$ErrorActionPreference = 'Stop'
{assignments}
$DaemonExe = {daemon_exe}
$DaemonArgs = {daemon_args}
$WebExe = {web_exe}
$WebArgs = {web_args}
if ($Mode -eq 'Daemon') {{
    & $DaemonExe @DaemonArgs
    exit $LASTEXITCODE
}}
if ($Mode -eq 'Web') {{
    & $WebExe @WebArgs
    exit $LASTEXITCODE
}}
$LogPath = Join-Path $PSScriptRoot 'supervisor.log'
function Write-SupervisorLog([string]$Message) {{
    try {{
        if ((Test-Path $LogPath) -and ((Get-Item $LogPath).Length -gt 1048576)) {{
            Move-Item -Path $LogPath -Destination ($LogPath + '.1') -Force
        }}
        $stamp = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
        Add-Content -Path $LogPath -Value ("[$stamp] $Message") -Encoding UTF8
    }} catch {{}}
}}
$Job = $null
try {{
    if (-not ('OpenA2AJob' -as [type])) {{
        Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;

public sealed class OpenA2AJob : IDisposable {{
    private IntPtr _handle;
    private const int JobObjectExtendedLimitInformation = 9;
    private const uint JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000;

    [StructLayout(LayoutKind.Sequential)]
    private struct JOBOBJECT_BASIC_LIMIT_INFORMATION {{
        public long PerProcessUserTimeLimit;
        public long PerJobUserTimeLimit;
        public uint LimitFlags;
        public UIntPtr MinimumWorkingSetSize;
        public UIntPtr MaximumWorkingSetSize;
        public uint ActiveProcessLimit;
        public UIntPtr Affinity;
        public uint PriorityClass;
        public uint SchedulingClass;
    }}

    [StructLayout(LayoutKind.Sequential)]
    private struct IO_COUNTERS {{
        public ulong ReadOperationCount;
        public ulong WriteOperationCount;
        public ulong OtherOperationCount;
        public ulong ReadTransferCount;
        public ulong WriteTransferCount;
        public ulong OtherTransferCount;
    }}

    [StructLayout(LayoutKind.Sequential)]
    private struct JOBOBJECT_EXTENDED_LIMIT_INFORMATION {{
        public JOBOBJECT_BASIC_LIMIT_INFORMATION BasicLimitInformation;
        public IO_COUNTERS IoInfo;
        public UIntPtr ProcessMemoryLimit;
        public UIntPtr JobMemoryLimit;
        public UIntPtr PeakProcessMemoryUsed;
        public UIntPtr PeakJobMemoryUsed;
    }}

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern IntPtr CreateJobObject(IntPtr lpJobAttributes, string lpName);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool SetInformationJobObject(IntPtr hJob, int infoType, IntPtr lpJobObjectInfo, uint cbJobObjectInfoLength);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool AssignProcessToJobObject(IntPtr hJob, IntPtr hProcess);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool CloseHandle(IntPtr hObject);

    public OpenA2AJob() {{
        _handle = CreateJobObject(IntPtr.Zero, null);
        if (_handle == IntPtr.Zero) throw new Win32Exception(Marshal.GetLastWin32Error());
        var info = new JOBOBJECT_EXTENDED_LIMIT_INFORMATION();
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        int len = Marshal.SizeOf(typeof(JOBOBJECT_EXTENDED_LIMIT_INFORMATION));
        IntPtr ptr = Marshal.AllocHGlobal(len);
        try {{
            Marshal.StructureToPtr(info, ptr, false);
            if (!SetInformationJobObject(_handle, JobObjectExtendedLimitInformation, ptr, (uint)len))
                throw new Win32Exception(Marshal.GetLastWin32Error());
        }} finally {{
            Marshal.FreeHGlobal(ptr);
        }}
    }}

    public bool AddProcess(IntPtr processHandle) {{
        return _handle != IntPtr.Zero && AssignProcessToJobObject(_handle, processHandle);
    }}

    public void Dispose() {{
        if (_handle != IntPtr.Zero) {{ CloseHandle(_handle); _handle = IntPtr.Zero; }}
    }}
}}
'@ -ErrorAction Stop
    }}
    $Job = New-Object OpenA2AJob
    $SelfAssigned = $Job.AddProcess([System.Diagnostics.Process]::GetCurrentProcess().Handle)
    Write-SupervisorLog ("supervisor started (pid=$PID, job_object=enabled, self_assigned=$SelfAssigned)")
}} catch {{
    Write-SupervisorLog ("supervisor started (pid=$PID, job_object=unavailable: " + $_.Exception.Message + ")")
}}
function Start-HiddenProcess([string]$FilePath, [string[]]$ArgumentList) {{
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $FilePath
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $quoted = foreach ($arg in $ArgumentList) {{
        if ($arg -eq '' -or $arg -match '[\\s"]') {{
            '"' + ($arg -replace '(\\\\*)"', '$1$1\\"' -replace '(\\\\+)$', '$1$1') + '"'
        }} else {{
            $arg
        }}
    }}
    $psi.Arguments = $quoted -join ' '
    return [System.Diagnostics.Process]::Start($psi)
}}
$Children = @(
    @{{ Name = 'daemon'; Exe = $DaemonExe; Args = $DaemonArgs; Proc = $null }},
    @{{ Name = 'web'; Exe = $WebExe; Args = $WebArgs; Proc = $null }}
)
try {{
    while ($true) {{
        foreach ($Child in $Children) {{
            if ($null -ne $Child.Proc -and $Child.Proc.HasExited) {{
                Write-SupervisorLog ("child $($Child.Name) exited (pid=$($Child.Proc.Id), code=$($Child.Proc.ExitCode)); restarting")
                $Child.Proc.Dispose()
                $Child.Proc = $null
            }}
            if ($null -eq $Child.Proc) {{
                try {{
                    $Child.Proc = Start-HiddenProcess $Child.Exe $Child.Args
                    Write-SupervisorLog ("started child $($Child.Name) (pid=$($Child.Proc.Id))")
                }} catch {{
                    Write-SupervisorLog ("error starting child $($Child.Name): " + $_.Exception.Message)
                    $Child.Proc = $null
                }}
            }}
        }}
        Start-Sleep -Seconds 5
    }}
}} finally {{
    foreach ($Child in $Children) {{
        if ($null -ne $Child.Proc) {{
            if (-not $Child.Proc.HasExited) {{
                try {{ $Child.Proc.Kill() }} catch {{}}
            }}
            $Child.Proc.Dispose()
        }}
    }}
    if ($null -ne $Job) {{ $Job.Dispose() }}
}}
"""
    register = f"""$ErrorActionPreference = 'Stop'
$User = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$Launcher = Join-Path $PSScriptRoot 'start-opena2a.ps1'
$Conhost = Join-Path $env:SystemRoot 'System32\\conhost.exe'
$PowerShell = Join-Path $env:SystemRoot 'System32\\WindowsPowerShell\\v1.0\\powershell.exe'
$TaskKill = Join-Path $env:SystemRoot 'System32\\taskkill.exe'
$ConfigFile = {_ps_literal(str(Path(environment['OPENA2A_CONFIG_DIR']) / 'ao-directory.json'))}
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $User
$Settings = New-ScheduledTaskSettingsSet `
    -ExecutionTimeLimit (New-TimeSpan -Seconds 0) `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew
foreach ($TaskName in @('OpenA2A-Daemon', 'OpenA2A-Web', 'OpenA2A')) {{
    $Existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($null -ne $Existing) {{
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if ($TaskName -ne 'OpenA2A') {{
            Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        }}
    }}
}}
try {{
    $Stale = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {{
        $_.ProcessId -ne $PID -and $null -ne $_.CommandLine -and (
            $_.CommandLine.IndexOf($Launcher, [StringComparison]::OrdinalIgnoreCase) -ge 0 -or
            $_.CommandLine.IndexOf($ConfigFile, [StringComparison]::OrdinalIgnoreCase) -ge 0 -or
            ($_.Name -match '^(opena2a|pythonw?)\\.exe$' -and $_.CommandLine -match '\\bopena2a(?:\\.exe)?\\b.*\\bdaemon\\s*$')
        )
    }}
    foreach ($Proc in $Stale) {{
        $PrevPref = $ErrorActionPreference
        try {{
            $ErrorActionPreference = 'Continue'
            & $TaskKill /PID $Proc.ProcessId /T /F 2>$null | Out-Null
        }} catch {{}} finally {{
            $ErrorActionPreference = $PrevPref
        }}
    }}
}} catch {{}}
$Arguments = '--headless "{{0}}" -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy RemoteSigned -File "{{1}}" -Mode All' -f $PowerShell, $Launcher
$Action = New-ScheduledTaskAction -Execute $Conhost -Argument $Arguments
Register-ScheduledTask -TaskName 'OpenA2A' -Action $Action -Trigger $Trigger -Settings $Settings -User $User -RunLevel Limited -Force
"""
    return {'start-opena2a.ps1': launch.encode('utf-8-sig'), 'register-tasks.ps1': register.encode('utf-8-sig')}


def _service_files(platform, home, config, data, command, service_dir, *, web_port=None):
    environment = {'OPENA2A_CONFIG_DIR': str(config), 'OPENA2A_DATA_DIR': str(data)}
    web = [*command, '--config', str(config / 'ao-directory.json')]
    if web_port is not None:
        if type(web_port) is not int or not 1 <= web_port <= 65535:
            raise SetupError('invalid_web_port')
        web.extend(['--port', str(web_port)])
    web.append('--no-open')
    commands = {'opena2a': [*command, 'daemon'], 'opena2a-web': web}
    target = Path(service_dir).absolute() if service_dir is not None else data / 'service'
    steps = []

    if platform.startswith('linux'):
        user_systemd = home / '.config' / 'systemd' / 'user'
        if service_dir is None:
            target = user_systemd
            runtime = os.environ.get('XDG_RUNTIME_DIR')
            if not (target.is_dir() or Path('/run/systemd/system').is_dir()
                    or (runtime and (Path(runtime) / 'systemd').is_dir())):
                return {}, {'status': 'unavailable', 'reason': 'No user systemd directory or runtime was found.',
                            'files': [], 'next_steps': []}
        services = {}
        for name, argv in commands.items():
            file = f'{name}.service'
            template = (_DATA / 'systemd' / file).read_text(encoding='utf-8')
            env_lines = [f'Environment={_unit_arg(f"{key}={value}")}' for key, value in environment.items()]
            # systemd disallows special characters in the executable token. Pass the path as a literal argument.
            exec_line = 'ExecStart=:env -- ' + ' '.join(map(_unit_arg, argv))
            services[file] = '\n'.join(
                '\n'.join([*env_lines, exec_line]) if line.startswith('ExecStart=') else line
                for line in template.splitlines()
            ).encode('utf-8') + b'\n'
        if target != user_systemd:
            steps.append('systemctl --user link ' + ' '.join(shlex.quote(str(target / file)) for file in services))
        steps.extend(('systemctl --user daemon-reload', 'systemctl --user enable --now ' + ' '.join(services)))
    elif platform == 'win32':
        services = _windows_scripts(command, web, environment)
        register = _ps_literal(str(target / 'register-tasks.ps1'))
        steps.append(f'powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File {register}')
    elif platform == 'darwin':
        services = {
            f'{name}.plist': plistlib.dumps({
                'Label': name, 'ProgramArguments': argv, 'EnvironmentVariables': environment, 'RunAtLoad': True,
            })
            for name, argv in commands.items()
        }
        steps.extend(f'launchctl bootstrap gui/$(id -u) {shlex.quote(str(target / file))}' for file in services)
    else:
        return {}, {'status': 'unavailable', 'reason': 'No service definitions are available for this platform.',
                    'files': [], 'next_steps': []}

    files = {target / name: content for name, content in services.items()}
    return files, {'status': 'available', 'files': [str(path) for path in files], 'next_steps': steps}


def apply_setup(*, register_mcp=False, install_service=False, dry_run=False, init_config=True, bundle_path=None,
                web_port=None, which=shutil.which, runner=run_command, home=None, platform=sys.platform,
                service_dir=None, with_subagent=False, unregister_mcp=None):
    """Plan or apply setup, keeping existing starter files and service definitions."""
    probe = probe_environment(which=which, runner=runner, home=home, platform=platform)
    config, data = Path(probe['config_dir']), Path(probe['data_dir'])
    user_home = (Path(home) if home is not None else Path.home()).absolute()
    executable = which('opena2a') if register_mcp or install_service else None
    command = [_executable_path(executable, platform)] if executable else [sys.executable, '-m', 'opena2a']
    starters = {}
    if init_config:
        starters = {
            config / 'accounts.toml': (_DATA / 'accounts.example.toml').read_bytes(),
            config / 'ao-directory.json': directory_template(data),
            config / 'daemon.toml': b'registry_config = "ao-directory.json"\nhuman_channel = "file"\n',
        }
    service = None
    if install_service:
        definitions, service = _service_files(platform, user_home, config, data, command, service_dir,
                                              web_port=web_port)
        starters.update(definitions)

    environment = config / 'environment.toml'
    changes = {}
    node = probe['tools']['node']
    subagent_skipped = {}
    subagent_env = None
    if register_mcp and with_subagent:
        if node['reusable']:
            subagent_env = {'PATH': _gui_safe_path(user_home, platform, node['path'])}
        else:
            subagent_skipped['subagent_skipped'] = {
                'code': 'node_too_old' if node['installed'] else 'node_missing',
                'version': node['version'],
            }
    if unregister_mcp == 'subagent':
        unregister_mcp = 'opena2a-subagent'
    if register_mcp or unregister_mcp:
        for client, paths in _mcp_paths(user_home, platform).items():
            for path in paths:
                if not path.parent.is_dir():
                    continue
                original = path.read_bytes() if os.path.lexists(path) else None
                content = original
                if register_mcp:
                    content = _mcp_registration(path, content, [*command, 'mcp', '--serve']) or content
                if subagent_env:
                    client_env = ({**subagent_env, 'OPENA2A_SUBAGENT_WAIT_CAP_SEC': '45'}
                                  if client == 'claude_desktop' else subagent_env)
                    extra_toml = {'startup_timeout_sec': 60, 'tool_timeout_sec': 1800}
                    if client == 'codex':
                        extra_toml['env_vars'] = ['OPENA2A_SUBAGENT_DEPTH', 'OPENA2A_SUBAGENT_MAX_DEPTH']
                    content = _mcp_registration(
                        path, content, [*command, 'subagent', 'mcp'], server_name='opena2a-subagent',
                        env=client_env, extra_toml=extra_toml,
                    ) or content
                if unregister_mcp and content is not None:
                    removed = _mcp_unregistration(path, content, server_name=unregister_mcp)
                    if removed is not None:
                        content = removed
                if content != original:
                    changes[path] = (original, content)

    bundle = None
    if bundle_path is not None:
        from .bundle import BundleError, import_bundle

        try:
            bundle = import_bundle(bundle_path, config_root=config, data_root=data, apply=not dry_run)
        except BundleError as error:
            raise SetupError(error.code) from None

    bundle_writes = bundle['would_write'] if bundle else []
    skipped = list(bundle['skipped_existing']) if bundle else []
    backups = list(bundle['backups']) if bundle else []
    creates = {}
    for path, content in starters.items():
        if str(path) in bundle_writes:
            continue
        if os.path.lexists(path):
            skipped.append(str(path))
        else:
            creates[path] = content

    if not dry_run:
        for root in (config, data):
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
        for path, value in creates.items():
            try:
                write_private(path, value, replace=False)
            except FileExistsError:
                skipped.append(str(path))
        write_private(environment, _environment_toml(probe))
        for path, (original, content) in changes.items():
            if original is not None:
                backups.append(str(backup_private(path, original)))
            write_private(path, content, replace=original is not None)

    return {
        **probe, 'mode': 'dry-run' if dry_run else 'apply', 'applied': not dry_run,
        'would_write': bundle_writes + [str(path) for path in (*creates, environment, *changes)
                                       if str(path) not in skipped],
        'skipped_existing': list(dict.fromkeys(skipped)), 'backups': backups, 'service': service, 'bundle': bundle,
        **subagent_skipped,
    }
