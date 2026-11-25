#requires -Version 5.1
[CmdletBinding()]
param(
    [string] $WheelPath,
    [string] $SourcePath,
    [string] $InstallDir,
    [int] $WebPort,
    [switch] $Gui,
    [switch] $NonInteractive,
    [switch] $RegisterMcp,
    [switch] $InstallService,
    [string] $BundlePath,
    [switch] $DryRun,
    [switch] $PackageOnly
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false

if ($WheelPath -and $SourcePath) { throw 'Choose one of -WheelPath or -SourcePath.' }
if ($Gui -and $NonInteractive) { throw 'Choose one of -Gui or -NonInteractive.' }
if ($WheelPath) {
    if ($WheelPath -notlike '*.whl' -or -not (Test-Path -LiteralPath $WheelPath -PathType Leaf)) {
        throw "Wheel not found: $WheelPath"
    }
    $Artifact = (Resolve-Path -LiteralPath $WheelPath).Path
} else {
    if (-not $SourcePath) { $SourcePath = Join-Path $PSScriptRoot '..\..' }
    if (-not (Test-Path -LiteralPath (Join-Path $SourcePath 'pyproject.toml') -PathType Leaf)) {
        throw "Source checkout not found: $SourcePath"
    }
    $Artifact = (Resolve-Path -LiteralPath $SourcePath).Path
}
if ($BundlePath) {
    $BundlePath = (Resolve-Path -LiteralPath $BundlePath).Path
}

function Invoke-InstallCommand([string] $File, [string[]] $Arguments) {
    if ($DryRun) {
        Write-Host ($File + ' ' + (($Arguments | ForEach-Object { '"' + $_ + '"' }) -join ' '))
    } else {
        & $File @Arguments
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
}

function Find-SupportedPython {
    $ErrorActionPreference = 'Continue'
    foreach ($Name in @('py', 'python')) {
        $Application = Get-Command $Name -CommandType Application -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if (-not $Application) { continue }
        $LauncherFlags = @()
        if ($Name -eq 'py') { $LauncherFlags = @('-3') }
        $VersionCheck = 'import sys; print(sys.executable) if sys.version_info >= (3, 11) else sys.exit(1)'
        $Interpreter = & $Application.Source @LauncherFlags -c $VersionCheck 2>$null
        if ($LASTEXITCODE -eq 0 -and $Interpreter) { return $Interpreter }
    }
    throw 'Install Python 3.11 or newer, or install uv.'
}

$Uv = Get-Command uv -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
if ($Uv -and -not $InstallDir) {
    $ToolDir = & $Uv.Source tool dir
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    $BinDir = & $Uv.Source tool dir --bin
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    $Scripts = Join-Path $ToolDir 'opena2a\Scripts'
    Invoke-InstallCommand $Uv.Source @('tool', 'install', '--python', '>=3.11', '--force', $Artifact)
} else {
    $Python = Find-SupportedPython
    $Venv = if ($InstallDir) { Join-Path $InstallDir 'venv' } else { Join-Path $env:LOCALAPPDATA 'opena2a\venv' }
    $Scripts = Join-Path $Venv 'Scripts'
    $BinDir = $Scripts
    Invoke-InstallCommand $Python @('-m', 'venv', $Venv)
    Invoke-InstallCommand (Join-Path $Scripts 'python.exe') @(
        '-m', 'pip', 'install', '--force-reinstall', $Artifact
    )
}
$WizardPython = Join-Path $Scripts 'python.exe'
$WizardPythonw = Join-Path $Scripts 'pythonw.exe'
$OpenA2A = Join-Path $BinDir 'opena2a.exe'
$ShortcutPath = Join-Path ([Environment]::GetFolderPath('Programs')) 'OpenA2A Setup Wizard.lnk'

if ($DryRun) {
    Write-Host "Add to user PATH if missing: $BinDir"
    Write-Host "Create shortcut: $ShortcutPath"
} else {
    if (-not (Test-Path -LiteralPath $OpenA2A -PathType Leaf) -or
        -not (Test-Path -LiteralPath $WizardPython -PathType Leaf)) {
        throw 'OpenA2A executables were not found in the installed environment.'
    }
    $UserPath = [Environment]::GetEnvironmentVariable('Path', 'User')
    $PathEntries = @($UserPath -split ';' | Where-Object { $_ })
    if ($BinDir.TrimEnd('\') -notin ($PathEntries | ForEach-Object {
        [Environment]::ExpandEnvironmentVariables($_).TrimEnd('\')
    })) {
        [Environment]::SetEnvironmentVariable('Path', (($PathEntries + $BinDir) -join ';'), 'User')
    }
    $env:Path = "$BinDir;$env:Path"
    $Shell = New-Object -ComObject WScript.Shell
    $Shortcut = $Shell.CreateShortcut($ShortcutPath)
    $Shortcut.TargetPath = $WizardPython
    if (Test-Path -LiteralPath $WizardPythonw -PathType Leaf) { $Shortcut.TargetPath = $WizardPythonw }
    $Shortcut.Arguments = '-m opena2a.installer_ui'
    $Shortcut.WorkingDirectory = $env:USERPROFILE
    $Shortcut.Description = 'Configure the local OpenA2A installation'
    $Shortcut.Save()
}

if ($PackageOnly) { return }

if ($NonInteractive) {
    $SetupExecutable = $OpenA2A
    $SetupArguments = @('setup', '--apply', '--non-interactive')
} else {
    $SetupExecutable = $WizardPython
    $SetupArguments = @('-m', 'opena2a.installer_ui')
}
if ($RegisterMcp) { $SetupArguments += '--register-mcp' }
if ($InstallService) { $SetupArguments += '--install-service' }
if ($WebPort -gt 0) { $SetupArguments += @('--web-port', [string]$WebPort) }
if ($BundlePath) { $SetupArguments += @('--bundle', $BundlePath) }
Invoke-InstallCommand $SetupExecutable $SetupArguments
