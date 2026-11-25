; Build from packaging\windows with ISCC /DAppVersion=<version> /DWheelPath=<absolute wheel path> opena2a.iss.
#ifndef AppVersion
  #error Define AppVersion with /DAppVersion=<version>
#endif
#ifndef WheelPath
  #error Define WheelPath with /DWheelPath=<absolute path to the built wheel>
#endif
#define WheelName ExtractFileName(WheelPath)

[Setup]
AppId=OpenA2A
AppName=OpenA2A
AppVersion={#AppVersion}
DefaultDirName={localappdata}\OpenA2A\Installer
PrivilegesRequired=lowest
DisableStartupPrompt=yes
DisableProgramGroupPage=yes
Uninstallable=no
OutputDir=..\..\dist
OutputBaseFilename=OpenA2A-Setup-{#AppVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern

[Files]
Source: "{#WheelPath}"; Flags: dontcopy
Source: "install.ps1"; Flags: dontcopy
Source: "..\..\README.md"; DestDir: "{app}"; Flags: ignoreversion

[Run]
Filename: "{userprograms}\OpenA2A Setup Wizard.lnk"; Description: "Launch the OpenA2A Setup Wizard"; Flags: postinstall shellexec skipifsilent nowait

[Code]
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Installer, Wheel, Arguments: String;
  ResultCode: Integer;
begin
  Result := '';
  ExtractTemporaryFile('install.ps1');
  ExtractTemporaryFile('{#WheelName}');
  Installer := ExpandConstant('{tmp}\install.ps1');
  Wheel := ExpandConstant('{tmp}\{#WheelName}');
  Arguments := '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "' + Installer +
    '" -WheelPath "' + Wheel + '"';
  if WizardSilent then
    Arguments := Arguments + ' -NonInteractive'
  else
    Arguments := Arguments + ' -PackageOnly';
  if not Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'), Arguments,
      ExpandConstant('{tmp}'), SW_HIDE, ewWaitUntilTerminated, ResultCode) then
    Result := 'PowerShell could not start: ' + SysErrorMessage(ResultCode)
  else if ResultCode <> 0 then
    Result := 'OpenA2A setup failed (exit code ' + IntToStr(ResultCode) +
      '). Run install.ps1 in PowerShell for details.';
end;
