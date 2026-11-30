; ============================================================
;  Engram Overlay — Inno Setup 통짜 installer (Model B / frozen)
;
;  frozen 번들(dist\engram-overlay\*)을 설치하고, GUI 로 수집한 옵션을
;  configure.ps1 에 넘겨 config/MCP/환경변수/바로가기를 구성한다.
;  사용자 머신에 conda/python 불필요.
;
;  빌드: build-installer.ps1 (ISCC 컴파일)
; ============================================================

#define AppName "AMBER (ENGRAM)"
#ifndef AppVersion
  #define AppVersion "0.0.0.0"
#endif
; 검증된 외부 renderer 버전. build-installer.ps1 이 installer/external-overlay.pin
; 에서 읽어 넘긴다 — 이 파일에 버전을 적어두면 릴리스마다 썩는다.
#ifndef ExternalOverlayVersion
  #define ExternalOverlayVersion "unpinned"
#endif
#define AppPublisher "Project AMBER"
#define AppExeName "engram-overlay.exe"
#ifndef BuildCompression
  #define BuildCompression "zip"
#endif
#ifndef BuildSolidCompression
  #define BuildSolidCompression "no"
#endif
#ifndef BuildOutputSuffix
  #define BuildOutputSuffix "-dev"
#endif

[Setup]
AppId={{A7E3C1D2-9B4F-4E6A-8C11-5D2F1A0B3E64}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher={#AppPublisher}
DefaultDirName={autopf}\EngramOverlay
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
; drt-notebookLM 처럼 setup.exe 를 프로젝트 루트에 생성 (.iss 기준 상위 = repo 루트)
OutputDir=..
OutputBaseFilename=AMBER_{#AppVersion}{#BuildOutputSuffix}_x64-setup
Compression={#BuildCompression}
SolidCompression={#BuildSolidCompression}
WizardStyle=modern
SetupIconFile=..\resource\icon.ico
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayIcon={app}\dist\engram-overlay\{#AppExeName}
; Inno Setup 6's Restart Manager support is a second, file-lock-specific
; safeguard. The exact-path helper below remains authoritative for roles
; which do not hold a copied file; never restart the old runtime.
CloseApplications=yes
; The default filter omits Python extension modules. Keep this scoped to
; installed executable/library artifacts so a locked win32gui.pyd is released.
CloseApplicationsFilter=*.exe,*.dll,*.pyd
RestartApplications=no

[Languages]
Name: "korean"; MessagesFile: "compiler:Languages\Korean.isl"

[Tasks]
Name: "autostart"; Description: "Windows 시작 시 자동 실행 (Startup 등록)"; Flags: unchecked

[Types]
Name: "custom"; Description: "내장 볼따구 + 선택 구성요소"; Flags: iscustom

[Components]
Name: "native"; Description: "Engram 및 내장 볼따구 (기본)"; Types: custom; Flags: fixed
Name: "addons"; Description: "애드온 — 선택 설치되는 부가 기능"
#include "addons\tree.iss"
Name: "external"; Description: "외부 오버레이 v{#ExternalOverlayVersion} — 설치만 하며 현재 캐릭터를 변경하지 않음"
#include "external-components\tree.iss"
Name: "sdk"; Description: "개발자 SDK — 안내와 예제 (오버레이 선택과 독립)"

[Files]
#include "addons\files.iss"
#include "external-components\files.iss"
Source: "component-status.ps1"; Flags: dontcopy
Source: "external-components.ps1"; Flags: dontcopy
; install 전 실행 중인 동일 설치본을 종료하기 위한 공통 helper (PrepareToInstall에서 추출)
Source: "stop-engram-processes.ps1"; Flags: dontcopy
; 실행 중인 브리지 exe 를 옆으로 비켜 두는 helper (PrepareToInstall 이 Restart Manager 검사 전에 호출)
Source: "sidestep-engram-bridge.ps1"; Flags: dontcopy
; frozen 번들 전체 (dist\engram-overlay\*). onedir 브리지(bridge\)는 버전 폴더로 따로 설치한다.
Source: "..\dist\engram-overlay\*"; DestDir: "{app}\dist\engram-overlay"; Excludes: "bridge\*"; Flags: recursesubdirs createallsubdirs ignoreversion
; onedir 브리지: 설치마다 바뀌는 경로 {app}\bridge\<AppVersion>\ . 열린 클라이언트 세션이 옛 버전
; 폴더를 계속 쓰므로 새 버전은 다른 폴더에 깔려 잠긴 파일과 부딪히지 않는다. 같은 버전 재설치는
; bridge.json 이 같으면 복사를 건너뛴다(BridgeCopyNeeded).
Source: "..\dist\engram-overlay\bridge\bridge.json"; Flags: dontcopy
Source: "..\dist\engram-overlay\bridge\*"; DestDir: "{app}\bridge\{#AppVersion}"; Flags: recursesubdirs createallsubdirs ignoreversion; Check: BridgeCopyNeeded
Source: "..\config\overlay.yaml"; DestDir: "{app}\dist\engram-overlay\config"; Flags: ignoreversion
Source: "..\config\config.yaml"; DestDir: "{app}\dist\engram-overlay\config"; Flags: ignoreversion
Source: "..\config\clients\copilot.md"; DestDir: "{app}\config\clients"; Flags: ignoreversion
; 공급자별 subagent 정의. 형식과 경로가 공급자마다 달라 한 파일을 세 곳에 복사하면
; 안 된다. 이전에는 소스 설치 경로(07_shims)만 이걸 배치해서, 설치본 사용자는
; planner/coder/servant 를 아예 받지 못했다.
Source: "..\config\agents\*"; DestDir: "{app}\config\agents"; Flags: recursesubdirs createallsubdirs ignoreversion
Source: "deploy_agent_definitions.ps1"; DestDir: "{app}\installer"; Flags: ignoreversion
Source: "templates\*"; DestDir: "{app}\installer\templates"; Flags: recursesubdirs createallsubdirs ignoreversion
Source: "mcp-bridge\*"; DestDir: "{app}\installer\mcp-bridge"; Flags: recursesubdirs createallsubdirs ignoreversion
Source: "..\.github\skills\*"; DestDir: "{app}\.github\skills"; Flags: recursesubdirs createallsubdirs ignoreversion
; 설치타임 구성기
Source: "configure.ps1"; DestDir: "{app}\installer"; Flags: ignoreversion
Source: "joint-startup.ps1"; DestDir: "{app}\installer"; Flags: ignoreversion
Source: "external-components.ps1"; DestDir: "{app}\installer"; Flags: ignoreversion
Source: "external-bundle.ps1"; DestDir: "{app}\installer"; Flags: ignoreversion
Source: "external-components.pin"; DestDir: "{app}\installer"; Flags: ignoreversion
Source: "external-wheel.ps1"; DestDir: "{app}\installer"; Flags: ignoreversion
Source: "stop-engram-processes.ps1"; DestDir: "{app}\installer"; Flags: ignoreversion
Source: "sidestep-engram-bridge.ps1"; DestDir: "{app}\installer"; Flags: ignoreversion
Source: "addons.ps1"; DestDir: "{app}\installer"; Flags: ignoreversion
; configure.ps1 이 검증된 외부 renderer 버전을 읽는다. 같이 배포되지 않으면 unpinned 로 떨어진다.
Source: "external-overlay.pin"; DestDir: "{app}\installer"; Flags: ignoreversion
Source: "external-overlay.ps1"; DestDir: "{app}\installer"; Flags: ignoreversion

[InstallDelete]
; 옛 onefile 브리지. 실행 중이면 PrepareToInstall/ssInstall 의 Sidestep 이 먼저 이름을 바꿔 둔다.
Type: files; Name: "{app}\dist\engram-overlay\engram-mcp-bridge.exe"

[UninstallDelete]
Type: files; Name: "{app}\dist\engram-overlay\engram-mcp-bridge.exe.*.old"
Type: filesandordirs; Name: "{app}\bridge"

[UninstallRun]
Filename: "powershell.exe"; \
  Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\installer\configure.ps1"" -Uninstall -InstallDir ""{app}"""; \
  Flags: runhidden; RunOnceId: "EngramConfigureUninstall"
Filename: "powershell.exe"; \
  Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\installer\sidestep-engram-bridge.ps1"" -Action CleanupTemp"; \
  Flags: runhidden; RunOnceId: "EngramBridgeTempCleanup"

[Code]
var
  DirPage: TInputDirWizardPage;
  ProviderPage: TInputOptionWizardPage;
  MakeYourOwnCheckBox: TNewCheckBox;
  QueryPage: TInputQueryWizardPage;
  ExistingExternalComponents: TArrayOfString;
  ExternalInventoryAvailable: Boolean;
  PreserveUserOwnedExternalDefault: Boolean;
  ExternalDefaultApplied: Boolean;
  SelectAllExternalButton: TNewButton;
  SelectNoneExternalButton: TNewButton;
  ExternalInventoryLabel: TNewStaticText;
  { ssPostInstall 의 RunConfigure 가 성공한 뒤에만 True. 그 외 종료는 모두 실패한 설치로 본다. }
  InstallCompleted: Boolean;

function ExistingExternalComponent(Id: String): Boolean;
var I: Integer;
begin
  Result := False;
  for I := 0 to GetArrayLength(ExistingExternalComponents) - 1 do
    if ExistingExternalComponents[I] = Id then Result := True;
end;

procedure ExtractComponentArtifact(Name: String; RelativePath: String);
begin
  ExtractTemporaryFile(Name);
  if not FileCopy(ExpandConstant('{tmp}\') + Name,
    ExpandConstant('{tmp}\component-bundle\') + RelativePath, False) then
    RaiseException('Unable to stage selected external component.');
end;

#include "external-components\code.iss"
#include "addons\code.iss"

{ 외부 전체 선택/해제 버튼은 external 컴포넌트 전용이다. WizardSelectComponents 는
  전체 선택 상태를 갈아치우므로, 언급하지 않은 addon 선택까지 지워버리지 않도록
  현재 선택된 addon 항목을 보존해 다시 넣어준다. }
function CurrentlySelectedAddonNames(): String;
var
  Names: TArrayOfString;
  I: Integer;
begin
  Result := '';
  Names := StringSplit(AllAddonComponentNames(), [','], stAll);
  for I := 0 to GetArrayLength(Names) - 1 do
    if WizardIsComponentSelected(Names[I]) then begin
      if Result <> '' then Result := Result + ',';
      Result := Result + Names[I];
    end;
end;

procedure SelectAllExternalClick(Sender: TObject);
var Selection: String;
begin
  Selection := 'native,' + AllExternalComponentNames();
  if WizardIsComponentSelected('sdk') then Selection := Selection + ',sdk';
  if CurrentlySelectedAddonNames() <> '' then Selection := Selection + ',' + CurrentlySelectedAddonNames();
  WizardSelectComponents(Selection);
end;

procedure SelectNoneExternalClick(Sender: TObject);
var Selection: String;
begin
  Selection := 'native';
  if WizardIsComponentSelected('sdk') then Selection := Selection + ',sdk';
  if CurrentlySelectedAddonNames() <> '' then Selection := Selection + ',' + CurrentlySelectedAddonNames();
  WizardSelectComponents(Selection);
end;

function DefaultDbDir(): String;
begin
  if DirExists('D:\') then
    Result := 'D:\intel_engram'
  else
    Result := ExpandConstant('{sd}') + '\intel_engram';
end;

function DecodeYamlScalar(Value: String): String;
var
  L: Integer;
begin
  Result := Trim(Value);
  L := Length(Result);
  if L >= 2 then
  begin
    if ((Result[1] = '"') and (Result[L] = '"')) or
       ((Result[1] = '''') and (Result[L] = '''')) then
      Result := Copy(Result, 2, L - 2);
  end;
end;

procedure LoadExistingUserPaths(var DbDir: String; var WorkDir: String);
var
  ConfigPath: String;
  Lines: TArrayOfString;
  I: Integer;
  Line: String;
  Clean: String;
  InDb: Boolean;
begin
  ConfigPath := ExpandConstant('{%USERPROFILE}\.engram\user.config.yaml');
  if not LoadStringsFromFile(ConfigPath, Lines) then
    Exit;

  InDb := False;
  for I := 0 to GetArrayLength(Lines) - 1 do
  begin
    Line := Lines[I];
    Clean := Trim(Line);
    if (Clean = '') or (Copy(Clean, 1, 1) = '#') then
      Continue;

    if Line = Clean then
    begin
      InDb := Clean = 'db:';
      if Pos('workdir:', Clean) = 1 then
      begin
        Line := DecodeYamlScalar(Copy(Clean, Length('workdir:') + 1, MaxInt));
        if Line <> '' then
          WorkDir := Line;
      end;
    end
    else if InDb and (Pos('root_dir:', Clean) = 1) then
    begin
      Line := DecodeYamlScalar(Copy(Clean, Length('root_dir:') + 1, MaxInt));
      if Line <> '' then
        DbDir := Line;
    end;
  end;
end;

procedure InitializeWizard();
var
  InitialDbDir: String;
  InitialWorkDir: String;
  StatusCode: Integer;
  I: Integer;
  InventoryText: String;
begin
  ExtractTemporaryFile('external-components.ps1');
  ExtractTemporaryFile('component-status.ps1');
  if Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
    '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "' + ExpandConstant('{tmp}\component-status.ps1') +
    '" -OutputPath "' + ExpandConstant('{tmp}\component-status.txt') + '"', '', SW_HIDE, ewWaitUntilTerminated, StatusCode) then begin
    ExternalInventoryAvailable := StatusCode = 0;
    if ExternalInventoryAvailable then LoadStringsFromFile(ExpandConstant('{tmp}\component-status.txt'), ExistingExternalComponents);
  end;
  if not ExternalInventoryAvailable then
    WizardForm.ComponentsList.Hint := '외부 설치 정보를 확인할 수 없습니다. 내장 볼따구만 설치하거나 외부 설치를 먼저 복구하세요.';
  { A detected user-owned runtime is preservation evidence, not permission to
    migrate it. Until an explicit migration workflow exists, installer-driven
    external component requests are suppressed for this ownership state. }
  PreserveUserOwnedExternalDefault := ExternalInventoryAvailable and
    ExistingExternalComponent('ownership=user-owned');
  WizardForm.ComponentsList.Height := WizardForm.ComponentsList.Height - ScaleY(55);
  SelectAllExternalButton := TNewButton.Create(WizardForm);
  SelectAllExternalButton.Parent := WizardForm.SelectComponentsPage;
  SelectAllExternalButton.Left := WizardForm.ComponentsList.Left;
  SelectAllExternalButton.Top := WizardForm.ComponentsList.Top + WizardForm.ComponentsList.Height + ScaleY(4);
  SelectAllExternalButton.Width := ScaleX(100);
  SelectAllExternalButton.Height := ScaleY(23);
  SelectAllExternalButton.Caption := '외부 전체 선택';
  SelectAllExternalButton.OnClick := @SelectAllExternalClick;
  SelectNoneExternalButton := TNewButton.Create(WizardForm);
  SelectNoneExternalButton.Parent := WizardForm.SelectComponentsPage;
  SelectNoneExternalButton.Left := SelectAllExternalButton.Left + SelectAllExternalButton.Width + ScaleX(8);
  SelectNoneExternalButton.Top := SelectAllExternalButton.Top;
  SelectNoneExternalButton.Width := ScaleX(100);
  SelectNoneExternalButton.Height := ScaleY(23);
  SelectNoneExternalButton.Caption := '외부 선택 해제';
  SelectNoneExternalButton.OnClick := @SelectNoneExternalClick;
  InventoryText := '';
  for I := 0 to GetArrayLength(ExistingExternalComponents) - 1 do
    if Pos('ownership=', ExistingExternalComponents[I]) <> 1 then begin
      if InventoryText <> '' then InventoryText := InventoryText + ', ';
      InventoryText := InventoryText + ExistingExternalComponents[I];
    end;
  if InventoryText = '' then InventoryText := '없음';
  if ExistingExternalComponent('ownership=user-owned') then
    InventoryText := '사용자 소유 런타임 (자동 변경 안 함) · ' + InventoryText;
  if not ExternalInventoryAvailable then InventoryText := '확인 불가 — 외부 설치 복구 필요 (내장 설치 가능)';
  ExternalInventoryLabel := TNewStaticText.Create(WizardForm);
  ExternalInventoryLabel.Parent := WizardForm.SelectComponentsPage;
  ExternalInventoryLabel.Left := WizardForm.ComponentsList.Left;
  ExternalInventoryLabel.Top := SelectAllExternalButton.Top + SelectAllExternalButton.Height + ScaleY(3);
  ExternalInventoryLabel.Width := WizardForm.ComponentsList.Width;
  ExternalInventoryLabel.Height := ScaleY(25);
  ExternalInventoryLabel.WordWrap := True;
  ExternalInventoryLabel.Caption := '기존: ' + InventoryText + ' · 체크 해제로 기존 항목을 삭제하지 않습니다.';
  InitialDbDir := DefaultDbDir();
  InitialWorkDir := InitialDbDir;
  LoadExistingUserPaths(InitialDbDir, InitialWorkDir);

  { 1) DB / 작업 디렉토리 }
  DirPage := CreateInputDirPage(wpSelectDir,
    'AMBER (ENGRAM) 데이터 위치', 'DB 와 작업 디렉토리를 선택하세요',
    'engram 의 지식 그래프 DB 와 위키가 저장될 위치입니다.', False, '');
  DirPage.Add('DB / 위키 디렉토리');
  DirPage.Add('작업 디렉토리 (engram 실행 시 기준 경로)');
  DirPage.Values[0] := InitialDbDir;
  DirPage.Values[1] := InitialWorkDir;

  { 2) CLI provider (라디오) }
  ProviderPage := CreateInputOptionPage(DirPage.ID,
    '기본 CLI 공급자', '오버레이가 기본으로 사용할 AI 공급자를 선택하세요',
    '나중에 트레이 메뉴에서 변경할 수 있습니다.', True, False);
  ProviderPage.Add('Copilot CLI');
  ProviderPage.Add('Antigravity (agy)');
  ProviderPage.Add('Codex CLI');
  ProviderPage.Add('Claude Code (직접)');
  ProviderPage.Add('Claude Code (Ollama 라우팅)');
  ProviderPage.Add('Ollama (로컬)');
  ProviderPage.SelectedValueIndex := 3;

  { 4) Ollama 모델 / Identity 이름 (선택) }
  QueryPage := CreateInputQueryPage(ProviderPage.ID,
    '추가 설정 (선택)', '비워두면 기본값을 사용합니다',
    'Ollama 를 쓰는 경우 모델명을, engram 이름을 미리 정하려면 입력하세요.');
  QueryPage.Add('Ollama 모델명 (예: qwen3.5:4b) — 선택', False);
  QueryPage.Add('Engram Identity 이름 — 선택', False);
end;

function ExternalOverlaySdkCode(): String;
begin
  if WizardIsComponentSelected('sdk') then
    Result := 'yes'
  else
    Result := 'no';
end;

function ProviderCode(): String;
begin
  case ProviderPage.SelectedValueIndex of
    0: Result := 'copilot';
    1: Result := 'antigravity';
    2: Result := 'codex';
    3: Result := 'claude-code';
    4: Result := 'claude-code-ollama';
    5: Result := 'ollama';
  else
    Result := 'claude-code';
  end;
end;

function GetConfigureParams(Param: String): String;
var
  Q: String;
  R: String;
begin
  Q := '"';
  R := '-InstallDir ' + Q + ExpandConstant('{app}') + Q;
  R := R + ' -DbDir ' + Q + DirPage.Values[0] + Q;
  R := R + ' -WorkDir ' + Q + DirPage.Values[1] + Q;
  R := R + ' -BridgeVersion "{#AppVersion}"';
  R := R + ' -CliProvider ' + ProviderCode();
  R := R + ' -ExternalOverlayMode none';
  if ExternalOverlayComponentsCode() <> '' then
    R := R + ' -ExternalOverlayComponents ' + Q + ExternalOverlayComponentsCode() + Q;
  R := R + ' -ExternalOverlaySdk ' + ExternalOverlaySdkCode();
  R := R + ' -ExternalComponentManifestPath ' + Q + ExpandConstant('{tmp}\component-bundle\engram-overlay-components.json') + Q;
  R := R + ' -Addons ' + Q + SelectedAddonComponentIds() + Q;
  R := R + ' -AddonPayloadRoot ' + Q + ExpandConstant('{tmp}\addon-bundle') + Q;
  if Trim(QueryPage.Values[0]) <> '' then
    R := R + ' -OllamaModel ' + Q + Trim(QueryPage.Values[0]) + Q;
  if Trim(QueryPage.Values[1]) <> '' then
    R := R + ' -IdentityName ' + Q + Trim(QueryPage.Values[1]) + Q;
  if WizardIsTaskSelected('autostart') then
    R := R + ' -AutoStart on'
  else
    R := R + ' -AutoStart off';
  R := R + ' -LaunchNow';
  Result := R;
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  { InitializeWizard runs before Inno has applied its normal component
    defaults. Apply the preservation default when the component page becomes
    active so an interactive user can still deliberately reselect entries. }
  if (CurPageID = wpSelectComponents) and
     PreserveUserOwnedExternalDefault and
     not ExternalDefaultApplied then
  begin
    WizardSelectComponents('native');
    ExternalDefaultApplied := True;
  end;

  { 설치 결과는 configure.ps1 이 판정한다(Python 적격성, 기존 런타임 소유권).
    위저드는 결과를 단정하지 않고 어디서 확인·변경하는지만 알린다. }
  if CurPageID <> wpFinished then
    Exit;
  if ExternalOverlayComponentsCode() <> '' then
    WizardForm.FinishedLabel.Caption := WizardForm.FinishedLabel.Caption + #13#10 + #13#10 +
      '캐릭터: 설정 > 오버레이에서 확인하고 언제든 바꿀 수 있습니다.';
  if WizardIsComponentSelected('sdk') then
    WizardForm.FinishedLabel.Caption := WizardForm.FinishedLabel.Caption + #13#10 +
      '개발자 SDK: %LOCALAPPDATA%\engram-overlay\sdk 에 안내와 예제를 준비했습니다.';

  { 네 번째 인지 표면. SDK 를 체크하지 않은 사람도 여기서 "직접 만들 수 있다"를
    알게 된다. [Run] 섹션으로 넣으면 configure 를 [Code] 에서만 실행하고 exit code
    를 전파한다는 이 installer 의 계약을 깬다 — 그래서 코드로 만든다. }
  if MakeYourOwnCheckBox = nil then begin
    MakeYourOwnCheckBox := TNewCheckBox.Create(WizardForm);
    MakeYourOwnCheckBox.Parent := WizardForm.FinishedPage;
    MakeYourOwnCheckBox.Left := WizardForm.FinishedLabel.Left;
    MakeYourOwnCheckBox.Top := WizardForm.FinishedLabel.Top + WizardForm.FinishedLabel.Height + ScaleY(16);
    MakeYourOwnCheckBox.Width := WizardForm.FinishedLabel.Width;
    MakeYourOwnCheckBox.Height := ScaleY(17);
    MakeYourOwnCheckBox.Caption := '나만의 캐릭터 만드는 법 보기';
    MakeYourOwnCheckBox.Checked := False;
  end;
end;

{ Install-in-progress marker. Must stay in sync with INSTALL_IN_PROGRESS_MARKER_NAME
  in core/integrations/engram_bootstrap.py. Generated Windows hook wrappers exit 0
  without launching the installed exe while a marker younger than 10 minutes exists,
  so a hook cannot load a half-replaced _internal and hold file locks. }
function InstallMarkerPath(): String;
begin
  Result := ExpandConstant('{%USERPROFILE}\.engram\install-in-progress');
end;

procedure CreateInstallMarker;
begin
  ForceDirectories(ExtractFileDir(InstallMarkerPath()));
  if not SaveStringToFile(InstallMarkerPath(), 'installing', False) then
    Log('Could not create install-in-progress marker: ' + InstallMarkerPath());
end;

procedure RemoveInstallMarker;
begin
  if FileExists(InstallMarkerPath()) then
    if not DeleteFile(InstallMarkerPath()) then
      Log('Could not delete install-in-progress marker: ' + InstallMarkerPath());
end;

function StoppedOverlayListPath(): String;
begin
  Result := ExpandConstant('{tmp}\engram-stopped-overlays.txt');
end;

function BridgeManifestPath(): String;
begin
  Result := ExpandConstant('{tmp}\engram-bridge-aside.txt');
end;

var
  BridgeCopyDecided: Boolean;
  BridgeCopyNeededValue: Boolean;

{ 같은 버전 재설치에서 bridge.json(버전+트리 해시)이 같으면 복사를 건너뛴다. 세션이 쓰고 있는
  파일을 다시 덮어써서 잠금 충돌이 나는 것을 피한다. 한 번만 판정해 모든 파일 항목이 같은 답을 쓴다. }
function BridgeCopyNeeded(): Boolean;
var
  InstalledDir: String;
  Installed, Staged: AnsiString;  { LoadStringFromFile fills an AnsiString }
begin
  if not BridgeCopyDecided then
  begin
    BridgeCopyDecided := True;
    BridgeCopyNeededValue := True;
    InstalledDir := ExpandConstant('{app}\bridge\{#AppVersion}');
    ExtractTemporaryFile('bridge.json');
    if FileExists(InstalledDir + '\engram-mcp-bridge.exe') and DirExists(InstalledDir + '\_internal') and
       LoadStringFromFile(InstalledDir + '\bridge.json', Installed) and
       LoadStringFromFile(ExpandConstant('{tmp}\bridge.json'), Staged) and (Installed = Staged) then
    begin
      BridgeCopyNeededValue := False;
      Log('Bridge {#AppVersion} already installed with identical bridge.json; skipping copy.');
    end;
  end;
  Result := BridgeCopyNeededValue;
end;

{ Action: Sidestep, Restore, Cleanup, CleanupTemp or CleanupBridgeVersions.
  Returns the helper exit code, -1 if it could not start. }
function RunBridgeHelper(const Stage, Action: String): Integer;
var
  ResultCode: Integer;
  Params: String;
begin
  Result := -1;
  ExtractTemporaryFile('sidestep-engram-bridge.ps1');
  Params := '-NoProfile -ExecutionPolicy Bypass -File "' +
    ExpandConstant('{tmp}\sidestep-engram-bridge.ps1') + '" -Action ' + Action +
    ' -ArtifactDir "' + ExpandConstant('{app}\dist\engram-overlay') + '"' +
    ' -ManifestPath "' + BridgeManifestPath() + '"' +
    ' -BridgeRoot "' + ExpandConstant('{app}\bridge') + '"' +
    ' -KeepVersion "{#AppVersion}"';
  if not Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'), Params,
    '', SW_HIDE, ewWaitUntilTerminated, ResultCode) then
    Log(Stage + ': bridge helper (' + Action + ') could not be launched.')
  else
  begin
    Log(Stage + ': bridge helper (' + Action + ') exit=' + IntToStr(ResultCode));
    Result := ResultCode;
  end;
end;

procedure RelaunchStoppedOverlays;
var
  Lines: TArrayOfString;
  I, J, ErrorCode: Integer;
  Seen: Boolean;
begin
  if not FileExists(StoppedOverlayListPath()) then Exit;
  if not LoadStringsFromFile(StoppedOverlayListPath(), Lines) then Exit;
  for I := 0 to GetArrayLength(Lines) - 1 do
  begin
    if (Lines[I] = '') or not FileExists(Lines[I]) then Continue;
    Seen := False;
    for J := 0 to I - 1 do
      if CompareText(Lines[J], Lines[I]) = 0 then Seen := True;
    if Seen then Continue;
    if Exec(Lines[I], '', ExtractFileDir(Lines[I]), SW_SHOWNORMAL, ewNoWait, ErrorCode) then
      Log('Install did not complete; relaunched overlay: ' + Lines[I])
    else
      Log('Install did not complete; could not relaunch overlay: ' + Lines[I]);
  end;
end;

procedure StopEngramProcesses(const Stage: String);
var
  ResultCode: Integer;
  Params: String;
begin
  ExtractTemporaryFile('stop-engram-processes.ps1');
  Params := '-NoProfile -ExecutionPolicy Bypass -File "' +
    ExpandConstant('{tmp}\stop-engram-processes.ps1') +
    '" -ArtifactDir "' + ExpandConstant('{app}\dist\engram-overlay') + '"' +
    ' -StoppedOverlayListPath "' + StoppedOverlayListPath() + '"';
  if not Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'), Params,
    '', SW_HIDE, ewWaitUntilTerminated, ResultCode) then
    Log(Stage + ': process-stop helper could not be launched.')
  else
    Log(Stage + ': process-stop helper exit=' + IntToStr(ResultCode));
end;

procedure DeinitializeSetup();
var
  ErrorCode: Integer;
begin
  { Covers abort and rollback as well as normal completion. }
  RemoveInstallMarker;
  if not InstallCompleted then
  begin
    { 취소, 롤백, 구성 실패: 비켜 둔 브리지와 종료한 오버레이를 원래대로 되돌린다. }
    if FileExists(BridgeManifestPath()) then
      RunBridgeHelper('DeinitializeSetup', 'Restore');
    RelaunchStoppedOverlays;
  end;
  if (MakeYourOwnCheckBox <> nil) and MakeYourOwnCheckBox.Checked then
    ShellExec('open', 'https://github.com/JJHbrams/engram-overlay#readme',
      '', '', SW_SHOWNORMAL, ewNoWait, ErrorCode);
end;

procedure RunConfigure;
var
  ResultCode: Integer;
  Params: String;
begin
  if (ExternalOverlayComponentsCode() <> '') and not ExternalInventoryAvailable then
    RaiseException('외부 설치 정보를 확인할 수 없습니다. 기존 파일은 보존되었습니다. 외부 항목 없이 다시 설치하거나 기존 설치를 복구하세요.');
  PrepareExternalComponentBundle();
  PrepareAddonBundle();
  WizardForm.StatusLabel.Caption := 'AMBER (ENGRAM) 구성 중 (config · MCP · 바로가기)...';
  Params := '-NoProfile -ExecutionPolicy Bypass -File "' +
    ExpandConstant('{app}\installer\configure.ps1') + '" ' + GetConfigureParams('');
  if not Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'), Params,
    ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, ResultCode) then
    RaiseException('AMBER (ENGRAM) 구성기를 실행하지 못했습니다.');
  if ResultCode <> 0 then
    RaiseException('AMBER (ENGRAM) 구성에 실패했습니다. 로그: ' +
      ExpandConstant('{%USERPROFILE}\.engram\logs') +
      ' (exit=' + IntToStr(ResultCode) + ')');
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssInstall then
  begin
    { Hook processes may have been spawned between PrepareToInstall and the file
      copy. The marker is already in place, so new ones exit immediately. }
    CreateInstallMarker;
    StopEngramProcesses('ssInstall');
    { PrepareToInstall 이후 열린 세션의 브리지도 같은 방식으로 비켜 둔다. }
    if RunBridgeHelper('ssInstall', 'Sidestep') <> 0 then
      RaiseException('실행 중인 MCP 브리지를 비켜 두지 못했습니다.');
  end;
  if CurStep = ssPostInstall then
  begin
    try
      RunConfigure;
      InstallCompleted := True;
    finally
      RemoveInstallMarker;
    end;
    { 어느 세션도 잡고 있지 않은 이전 .old 브리지는 지운다. 잠긴 것은 조용히 남긴다. }
    RunBridgeHelper('ssPostInstall', 'Cleanup');
    { 현재 버전이 아니고 어느 세션도 쓰지 않는 브리지 버전 폴더, 그리고 옛 onefile 브리지가
      %TEMP% 에 남긴 _MEI 폴더를 정리한다. 둘 다 실패해도 설치는 성공이다. }
    RunBridgeHelper('ssPostInstall', 'CleanupBridgeVersions');
    RunBridgeHelper('ssPostInstall', 'CleanupTemp');
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
  HelperPath: String;
  Params: String;
begin
  { Silent installs never visit the component page. Enforce the same safe
    default here, after Inno has finished resolving its default selection. }
  if PreserveUserOwnedExternalDefault and WizardSilent then
    WizardSelectComponents('native');
  { Marker first: hook wrappers fail open from here until setup ends. }
  CreateInstallMarker;
  ExtractTemporaryFile('stop-engram-processes.ps1');
  HelperPath := ExpandConstant('{tmp}\stop-engram-processes.ps1');
  Params := '-NoProfile -ExecutionPolicy Bypass -File "' + HelperPath +
    '" -ArtifactDir "' + ExpandConstant('{app}\dist\engram-overlay') + '"';
  Log('PrepareToInstall: stopping installed artifact processes under ' +
    ExpandConstant('{app}\dist\engram-overlay'));
  if (not Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'), Params,
    '', SW_HIDE, ewWaitUntilTerminated, ResultCode)) then
  begin
    Log('PrepareToInstall: process-stop helper could not be launched.');
    Result := '실행 중인 AMBER (ENGRAM) 프로세스를 종료하지 못했습니다.';
    Exit;
  end;
  Log('PrepareToInstall: process-stop helper exit=' + IntToStr(ResultCode));
  if ResultCode <> 0 then
  begin
    Result := '실행 중인 AMBER (ENGRAM) 프로세스를 종료하지 못했습니다. (exit=' + IntToStr(ResultCode) + ')';
    Exit;
  end;
  { Setup 은 이 함수가 끝난 뒤 Restart Manager 로 사용 중 파일을 검사한다. 실행 중인 브리지는
    클라이언트 세션 소유라 종료하지 않고 이름만 옆으로 바꿔서, 다른 잠긴 파일만 설치를 막게 한다. }
  Log('PrepareToInstall: moving running bridge aside under ' +
    ExpandConstant('{app}\dist\engram-overlay'));
  ResultCode := RunBridgeHelper('PrepareToInstall', 'Sidestep');
  if ResultCode <> 0 then
  begin
    Result := '실행 중인 MCP 브리지를 비켜 두지 못했습니다. (exit=' + IntToStr(ResultCode) + ')';
  end;
end;
