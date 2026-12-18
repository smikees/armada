; ARMADA — Windows installer (launch plan 5.2, ADR-009). Compiled by tools/build_installer.py:
;   ISCC /DAppVersion=<version> /DStage=<build\installer\ARMADA> /O<dist> installer\armada.iss
;
; Per-user, no admin: installs to %LOCALAPPDATA%\Programs\ARMADA. The payload is the staged folder:
;   python\          the python.org embeddable Python + the pinned packages (ADR-009)
;   armada\          the app — the one folder the updater (5.4) replaces
;   installed.json   the marker that makes the updater treat this as an installed copy
;   licenses\, LICENSE, THIRD_PARTY_NOTICES.md, armada.ico
; Never touches ~\.armada or any realm: those are the user's, and survive uninstalling.

#ifndef AppVersion
  #error Pass /DAppVersion=<version> (tools/build_installer.py does)
#endif
#ifndef Stage
  #define Stage "..\build\installer\ARMADA"
#endif
#ifndef Redist
  #define Redist "..\build\installer\redist"
#endif

#define AppName "ARMADA"
; Must match armada/app.py's _APP_ID: the Start-menu shortcut carrying it is what lets Windows show
; ARMADA's own name and icon on its notifications and taskbar button.
#define AppUserModelID "Stamih.ARMADA.App"
#define AppExe "{app}\python\ARMADA.exe"

[Setup]
#ifdef SignWindows
; Signing only the outer installer leaves its extracted .tmp executable blocked by App Control.
SignTool=ArmadaSigning
SignedUninstaller=yes
#endif
AppId={{C7FEBEB8-88A6-442A-B1EB-22BD3E9D2BCD}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion} (beta)
AppPublisher=Mihai Stanculescu
AppPublisherURL=https://github.com/smikees/armada
AppSupportURL=mailto:armada@stamih.com
AppUpdatesURL=https://github.com/smikees/armada/releases
VersionInfoVersion={#AppVersion}
DefaultDirName={autopf}\{#AppName}
DisableProgramGroupPage=yes
; Show the Welcome page (off by default since Inno Setup 6): it's where the branded panel greets you.
DisableWelcomePage=no
DisableDirPage=auto
PrivilegesRequired=lowest
UsedUserAreasWarning=no
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
; Windows 10 1809, the oldest Windows Claude Code supports.
MinVersion=10.0.17763
LicenseFile={#Stage}\LICENSE
SetupIconFile={#Stage}\armada.ico
UninstallDisplayIcon={app}\armada.ico
UninstallDisplayName={#AppName}
; Branded (Mihai, 2026-09-25). "modern dynamic" follows Windows' light/dark setting. The panel on the
; Welcome and Finished pages is ARMADA's navy with the white lockup, so it suits both; the mark at
; the top right of the other pages is the colour symbol in light mode and the white one in dark.
; Several sizes each so Setup picks the sharpest for the display's scaling (tools/build_installer_art.py).
WizardStyle=modern dynamic
WizardImageFile=art\panel-202.png,art\panel-269.png,art\panel-336.png,art\panel-430.png
WizardImageFileDynamicDark=art\panel-202.png,art\panel-269.png,art\panel-336.png,art\panel-430.png
WizardImageBackColor=#041733
WizardImageBackColorDynamicDark=#041733
WizardSmallImageFile=art\mark-58.png,art\mark-77.png,art\mark-97.png,art\mark-124.png
WizardSmallImageFileDynamicDark=art\mark-dark-58.png,art\mark-dark-77.png,art\mark-dark-97.png,art\mark-dark-124.png
Compression=lzma2/max
SolidCompression=yes
OutputBaseFilename=ARMADA-Setup-{#AppVersion}
; Preflight refuses files in use before destructive install steps. Never force-close
; unrelated applications that inherited a runtime DLL from an older launcher.
CloseApplications=no
SetupLogging=yes

[Messages]
WelcomeLabel1=Welcome to ARMADA
WelcomeLabel2=ARMADA is your standing team of AI agents: a realm you direct, each agent with its own personality, memory, skills and scheduled jobs, running on your own computer with your Claude, ChatGPT or Google account.%n%nThis installs [name/ver] for you alone. It needs no administrator rights. Setup helps you connect Claude Code, Codex CLI or Gemini through Antigravity CLI; you sign in on the provider's website.
FinishedHeadingLabel=ARMADA is ready
FinishedLabel=ARMADA is installed. It will guide you through choosing a folder for your realms the first time it opens.

[Tasks]
Name: "desktopicon"; Description: "Put an ARMADA shortcut on the desktop"
Name: "claudecli"; Description: "Install or update Claude Code CLI (optional; downloads from Anthropic)"; Flags: unchecked
Name: "codexcli"; Description: "Install or update Codex CLI (optional; downloads from OpenAI)"; Flags: unchecked
Name: "geminicli"; Description: "Install or update Antigravity CLI for Gemini (optional; downloads from Google)"; Flags: unchecked

[InstallDelete]
; A clean program folder each time: the updater may have replaced armada\ since the last install,
; and a stale python\ could keep a package this version no longer ships.
Type: filesandordirs; Name: "{app}\armada"
Type: filesandordirs; Name: "{app}\armada.staged"
Type: filesandordirs; Name: "{app}\armada.staging-tmp"
Type: filesandordirs; Name: "{app}\python"
Type: filesandordirs; Name: "{app}\licenses"
Type: filesandordirs; Name: "{app}\armada.previous"
Type: filesandordirs; Name: "{app}\.armada-processes"
Type: filesandordirs; Name: "{app}\.armada-staging-*"
Type: files; Name: "{app}\.armada-update*"

[Files]
Source: "{#Stage}\*"; DestDir: "{app}"; Excludes: "\installed.json,__pycache__,*.pyc,*.pyo"; Flags: ignoreversion recursesubdirs createallsubdirs
; Publish the compatibility marker only after every installed payload file verifies.
Source: "{#Stage}\installed.json"; DestDir: "{app}"; Flags: ignoreversion; BeforeInstall: VerifyInstalledPayload
; Microsoft's WebView2 bootstrapper, unpacked (and run, below) only when the runtime is missing.
; Without WebView2 the window falls back to Internet Explorer's engine and can't draw the app.
Source: "{#Redist}\MicrosoftEdgeWebview2Setup.exe"; Flags: dontcopy
Source: "check-install-files.ps1"; Flags: dontcopy
Source: "verify-install-files.ps1"; Flags: dontcopy
Source: "{#Stage}\..\payload-hashes.json"; Flags: dontcopy

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{#AppExe}"; Parameters: "-m armada app"; WorkingDir: "{app}"; \
  IconFilename: "{app}\armada.ico"; AppUserModelID: "{#AppUserModelID}"; Comment: "Your standing team of AI agents"
Name: "{autodesktop}\{#AppName}"; Filename: "{#AppExe}"; Parameters: "-m armada app"; WorkingDir: "{app}"; \
  IconFilename: "{app}\armada.ico"; Comment: "Your standing team of AI agents"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: none; \
  ValueName: "ARMADA Scheduler"; Flags: deletevalue

[Run]
Filename: "{#AppExe}"; Parameters: "-m armada app"; WorkingDir: "{app}"; Description: "Open ARMADA now"; \
  Flags: postinstall nowait skipifsilent

[UninstallDelete]
; What the app and the updater created after install. ~\.armada and the realms are not here, on purpose.
Type: filesandordirs; Name: "{app}\armada"
Type: filesandordirs; Name: "{app}\armada.staged"
Type: filesandordirs; Name: "{app}\armada.previous"
Type: filesandordirs; Name: "{app}\armada.staging-tmp"
Type: filesandordirs; Name: "{app}\python"
Type: dirifempty; Name: "{app}"
Type: filesandordirs; Name: "{app}\.armada-processes"
Type: filesandordirs; Name: "{app}\.armada-staging-*"
Type: files; Name: "{app}\.armada-update*"
Type: dirifempty; Name: "{app}"

[Code]
const
  WebView2Client = '{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}';

function HasVersion(Root: Integer; Key: String): Boolean;
var
  V: String;
begin
  Result := RegQueryStringValue(Root, Key, 'pv', V) and (V <> '') and (V <> '0.0.0.0');
end;

{ Microsoft's documented check: a "pv" version under EdgeUpdate\Clients, machine-wide or per user. }
function WebView2Installed(): Boolean;
begin
  Result := HasVersion(HKLM32, 'SOFTWARE\Microsoft\EdgeUpdate\Clients\' + WebView2Client)
    or HasVersion(HKCU, 'Software\Microsoft\EdgeUpdate\Clients\' + WebView2Client);
end;

{ ARMADA finds Claude Code on the PATH, like a terminal would. }
function ClaudeFound(): Boolean;
var
  P: String;
begin
  P := GetEnv('PATH');
  Result := (FileSearch('claude.exe', P) <> '') or (FileSearch('claude.cmd', P) <> '')
    or FileExists(ExpandConstant('{%USERPROFILE}\.local\bin\claude.exe'));
end;

function GeminiFound(): Boolean;
var
  P: String;
begin
  P := GetEnv('PATH');
  Result := (FileSearch('agy.exe', P) <> '')
    or FileExists(ExpandConstant('{localappdata}\agy\bin\agy.exe'));
end;

function CodexFound(): Boolean;
var
  P: String;
begin
  P := GetEnv('PATH');
  Result := (FileSearch('codex.exe', P) <> '') or (FileSearch('codex.cmd', P) <> '')
    or FileExists(ExpandConstant('{localappdata}\Programs\OpenAI\Codex\bin\codex.exe'))
    or FileExists(ExpandConstant('{%APPDATA}\npm\codex.cmd'));
end;

{ Stop ARMADA's own window and scheduler — only processes running this install's Python, never any
  other Python on the machine — so their files can be replaced or removed. }
procedure StopArmada(Dir: String);
var
  Rc: Integer;
  SafeDir: String;
begin
  if not DirExists(Dir) then
    Exit;
  Log('Stopping ARMADA processes running from ' + Dir);
  SafeDir := Dir;
  StringChangeEx(SafeDir, '''', '''''', True);
  Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
    '-NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "' +
    'Get-CimInstance Win32_Process | ' +
    'Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith(''' + SafeDir + '\python\'', ''OrdinalIgnoreCase'') } | ' +
    'ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop }; Start-Sleep -Milliseconds 500"',
    '', SW_HIDE, ewWaitUntilTerminated, Rc);
  Log('Stop exit code: ' + IntToStr(Rc));
end;

{ WebView2, when it's missing (rare on Windows 11; possible on Windows 10 or a trimmed image).
  Microsoft's bootstrapper installs it for this user, without admin rights, unless the machine has
  a machine-wide Edge updater, in which case it must go in for all users, and that needs admin rights
  (seen in Windows Sandbox: error 0x80040902 unelevated). So: try quietly first; if it's still
  missing, ask, and run it again with Windows' admin prompt. A silent install can't ask, so it leaves
  the app to explain (it refuses to open without WebView2 and says where to get it). }
procedure InstallWebView2();
var
  Exe: String;
  Rc: Integer;
begin
  if WebView2Installed() then
    Exit;
  ExtractTemporaryFile('MicrosoftEdgeWebview2Setup.exe');
  Exe := ExpandConstant('{tmp}\MicrosoftEdgeWebview2Setup.exe');
  WizardForm.StatusLabel.Caption := 'Installing Microsoft Edge WebView2 (ARMADA''s window uses it)...';
  Exec(Exe, '/silent /install', '', SW_HIDE, ewWaitUntilTerminated, Rc);
  Log('WebView2 bootstrapper (this user): exit code ' + IntToStr(Rc));
  if WebView2Installed() or WizardSilent() then
    Exit;
  if MsgBox('ARMADA''s window needs Microsoft Edge WebView2, a free part of Windows from Microsoft. ' +
      'On this computer it has to be installed for all users, so Windows will ask you to allow it.' + #13#10#13#10 +
      'Install it now?', mbConfirmation, MB_YESNO) = IDYES then
  begin
    if ShellExec('runas', Exe, '/silent /install', '', SW_HIDE, ewWaitUntilTerminated, Rc) then
      Log('WebView2 bootstrapper (all users): exit code ' + IntToStr(Rc))
    else
      Log('WebView2 bootstrapper (all users): not started, error ' + IntToStr(Rc));
  end;
end;

procedure InstallProviderCLI(Provider: String; LabelText: String);
var
  Rc: Integer;
begin
  WizardForm.StatusLabel.Caption := 'Installing ' + LabelText + ' (this may take a few minutes)...';
  if Exec(ExpandConstant('{app}\python\python.exe'), '-m armada.provider_install ' + Provider,
      ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, Rc) and (Rc = 0) then
    Log(LabelText + ': installation complete')
  else begin
    Log(LabelText + ': installation failed');
    if not WizardSilent() then
      MsgBox(LabelText + ' could not be installed. You can retry from ARMADA setup. ' +
        'Check your internet connection before trying again.', mbInformation, MB_OK);
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
  begin
    InstallWebView2();
    if WizardIsTaskSelected('claudecli') then
      InstallProviderCLI('claude', 'Claude Code CLI');
    if WizardIsTaskSelected('codexcli') then
      InstallProviderCLI('codex', 'Codex CLI');
    if WizardIsTaskSelected('geminicli') then
      InstallProviderCLI('gemini', 'Antigravity CLI for Gemini');
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Rc: Integer;
  Report: String;
  Detail: AnsiString;
begin
  Result := '';
  ExtractTemporaryFile('check-install-files.ps1');
  Report := ExpandConstant('{tmp}\install-preflight.txt');
  if not Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
      '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "' +
      ExpandConstant('{tmp}\check-install-files.ps1') + '" -InstallRoot "' +
      ExpandConstant('{app}') + '" -Report "' + Report + '"',
      '', SW_HIDE, ewWaitUntilTerminated, Rc) then
    Result := 'Setup could not check the existing installation. No files have been changed. Retry Setup.'
  else if Rc <> 0 then begin
    if LoadStringFromFile(Report, Detail) then
      Result := UTF8Decode(Detail);
    if Result = '' then
      Result := 'Setup could not check the existing installation. Quit ARMADA and retry Setup.';
  end;
end;

procedure VerifyInstalledPayload();
var
  Rc: Integer;
  Report, Message: String;
  Detail: AnsiString;
begin
  ExtractTemporaryFile('verify-install-files.ps1');
  ExtractTemporaryFile('payload-hashes.json');
  Report := ExpandConstant('{tmp}\install-verification.txt');
  Message := 'Setup could not verify the installed files. Run Setup again before opening ARMADA.';
  if not Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
      '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "' +
      ExpandConstant('{tmp}\verify-install-files.ps1') + '" -InstallRoot "' +
      ExpandConstant('{app}') + '" -Manifest "' + ExpandConstant('{tmp}\payload-hashes.json') +
      '" -Report "' + Report + '"', '', SW_HIDE, ewWaitUntilTerminated, Rc) then
    RaiseException(Message);
  if Rc <> 0 then begin
    if LoadStringFromFile(Report, Detail) and (Detail <> '') then
      Message := UTF8Decode(Detail);
    RaiseException(Message);
  end;
  Log('All installed payload hashes verified before the compatibility marker.');
end;

procedure CurPageChanged(CurPageID: Integer);
var
  Notes: String;
begin
  if CurPageID = wpFinished then
  begin
    Notes := '';
    if not WebView2Installed() then
      Notes := Notes + #13#10#13#10 + 'One thing first: ARMADA''s window needs Microsoft Edge WebView2, ' +
        'and it isn''t installed yet (it needs the internet, and on some computers permission to ' +
        'install for all users). It''s free from Microsoft: ' +
        'https://developer.microsoft.com/microsoft-edge/webview2/';
    if not ClaudeFound() and not CodexFound() and not GeminiFound() then
      Notes := Notes + #13#10#13#10 + 'Connect Claude Code, Codex CLI or Gemini through Antigravity CLI to run your agents. ' +
        'ARMADA''s setup can install any of these CLIs and opens provider sign-in. You can connect one or more.';
    if Notes <> '' then
      WizardForm.FinishedLabel.Caption := WizardForm.FinishedLabel.Caption + Notes;
  end;
end;

function InitializeUninstall(): Boolean;
begin
  StopArmada(ExpandConstant('{app}'));
  Result := True;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if (CurUninstallStep = usPostUninstall) and not UninstallSilent() then
    MsgBox('ARMADA has been removed. Your realms and your settings folder (.armada in your user folder) ' +
      'were left exactly as they were, so reinstalling picks up where you left off. Delete them yourself ' +
      'if you don''t want them any more.', mbInformation, MB_OK);
end;
