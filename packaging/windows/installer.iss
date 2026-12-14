#define Product "北洋工作台"
#define Program "BeiyangWorkbench.exe"
#ifndef Version
#define Version "4.0.0-dev"
#endif
#ifndef VersionInfoVersion
#define VersionInfoVersion "4.0.0.0"
#endif

[Setup]
AppId={{3B5A2E84-D41C-4215-94D9-22F0933631B2}
AppName={#Product}
AppVersion={#Version}
AppVerName={#Product} {#Version}
VersionInfoVersion={#VersionInfoVersion}
DefaultDirName={localappdata}\Programs\BeiyangWorkbench
DefaultGroupName={#Product}
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
DisableProgramGroupPage=yes
DisableDirPage=no
DisableWelcomePage=no
UsePreviousAppDir=yes
UsePreviousLanguage=no
UsePreviousTasks=no
WizardStyle=modern
CloseApplications=yes
CloseApplicationsFilter=*.exe
RestartApplications=yes
UninstallDisplayIcon={app}\{#Program}
SetupIconFile=..\..\assets\wechat_todo.ico
OutputDir=..\..\dist
OutputBaseFilename=BeiyangWorkbench-{#Version}-win-x64-Setup
Compression=lzma2/fast
SolidCompression=yes
; The isolated installation test writes no shell shortcuts or uninstall registry entry.
CreateUninstallRegKey=not IsSandbox

[Languages]
Name: "zh"; MessagesFile: "..\..\build\windows\ChineseSimplified.isl"

[Messages]
WelcomeLabel1=安装北洋工作台
WelcomeLabel2=此安装包仅为当前 Windows 用户安装，无需管理员权限。%n%n程序和个人数据分开保存。覆盖更新或卸载只处理程序文件，任务、设置和材料会保留。%n%n如果旧版数据放在原程序旁，请先备份整个旧目录，不要删除旧文件。

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; Check: not IsSandbox
Name: "autostart"; Description: "开机自动启动北洋工作台"; Flags: unchecked; Check: not IsSandbox

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "BeiyangWorkbench"; ValueData: """{app}\{#Program}"""; Tasks: autostart; Flags: uninsdeletevalue; Check: not IsSandbox

[Files]
Source: "..\..\build\windows\app\BeiyangWorkbench\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{userprograms}\{#Product}"; Filename: "{app}\{#Program}"; WorkingDir: "{app}"; Check: not IsSandbox
Name: "{userdesktop}\{#Product}"; Filename: "{app}\{#Program}"; WorkingDir: "{app}"; Tasks: desktopicon; Check: not IsSandbox

[Run]
Filename: "{app}\{#Program}"; Description: "启动北洋工作台"; Flags: nowait postinstall skipifsilent; Check: not IsSandbox

[Code]
function IsSandbox: Boolean;
begin
  Result := WizardSilent and (ExpandConstant('{param:SANDBOX|0}') = '1');
end;
