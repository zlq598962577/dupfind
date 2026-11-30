; dupfind 安装脚本：标准用户免 UAC，装到 %LOCALAPPDATA%\Programs\dupfind
; 编译：ISCC.exe packaging\dupfind.iss /DAppVersion=0.2.0

#ifndef AppVersion
  #define AppVersion "0.2.0"
#endif

#define AppName "dupfind"
#define AppPublisher "dupfind"
#define AppExeName "dupfind.exe"
#define AppId "{{7C4F2E31-8A5B-4D6E-9C17-2F83B5A0D641}"

[Setup]
AppId={#AppId}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher={#AppPublisher}
DefaultDirName={localappdata}\Programs\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist\installer
OutputBaseFilename=dupfind-{#AppVersion}-setup
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayIcon={app}\{#AppExeName}
UninstallDisplayName={#AppName}
LicenseFile=..\LICENSE
CloseApplications=yes
RestartApplications=no
; 用户数据在 %LOCALAPPDATA%\dupfind，卸载时保留：里面是扫描报告与隔离区还原记录

[Languages]
; Default.isl 打底 + 中文覆盖：官方发行包不含完整中文翻译，
; 缺失的条目自动回落英文，编译时不再刷一屏警告。
Name: "chinesesimp"; MessagesFile: "compiler:Default.isl,ChineseSimplified.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务:"; Flags: unchecked
Name: "addtopath"; Description: "把 dupfind-cli 加入 PATH（高级用户）"; GroupDescription: "附加任务:"; Flags: unchecked

[Files]
Source: "..\dist\dupfind\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\dupfind"; Filename: "{app}\{#AppExeName}"
Name: "{group}\卸载 dupfind"; Filename: "{uninstallexe}"
Name: "{autodesktop}\dupfind"; Filename: "{app}\{#AppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExeName}"; Description: "启动 dupfind"; Flags: nowait postinstall skipifsilent

[Registry]
; 不能加 uninsdeletevalue：PATH 是一个共用的值，删掉整条会把用户原有的
; 其他路径一起清空。卸载时用 [Code] 里的 RemoveFromPath 精确摘掉本目录。
Root: HKCU; Subkey: "Environment"; ValueType: expandsz; ValueName: "Path"; \
    ValueData: "{olddata};{app}"; Tasks: addtopath; Check: NeedsAddPath(ExpandConstant('{app}'))

[UninstallDelete]
; 只清安装目录里的残留，绝不动 %LOCALAPPDATA%\dupfind（用户报告与隔离区）
Type: filesandordirs; Name: "{app}\_internal"

[Code]
function NeedsAddPath(Param: string): Boolean;
var
  OrigPath: string;
begin
  if not RegQueryStringValue(HKCU, 'Environment', 'Path', OrigPath) then
  begin
    Result := True;
    exit;
  end;
  Result := Pos(';' + Uppercase(Param) + ';', ';' + Uppercase(OrigPath) + ';') = 0;
end;

procedure RemoveFromPath(Param: string);
var
  OrigPath, Target, Candidate: string;
  Parts: TStringList;
  I: Integer;
begin
  if not RegQueryStringValue(HKCU, 'Environment', 'Path', OrigPath) then
    exit;
  Target := Uppercase(Param);
  Parts := TStringList.Create;
  try
    Parts.Delimiter := ';';
    Parts.StrictDelimiter := True;
    Parts.DelimitedText := OrigPath;
    for I := Parts.Count - 1 downto 0 do
    begin
      Candidate := Trim(Parts[I]);
      if (Candidate <> '') and (Uppercase(Candidate) = Target) then
        Parts.Delete(I);
    end;
    RegWriteExpandStringValue(HKCU, 'Environment', 'Path', Parts.DelimitedText);
  finally
    Parts.Free;
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then
    RemoveFromPath(ExpandConstant('{app}'));

  if CurUninstallStep = usPostUninstall then
  begin
    if MsgBox('是否同时删除扫描报告与隔离区记录？' + #13#10 +
              '位置：' + ExpandConstant('{localappdata}\dupfind') + #13#10 + #13#10 +
              '选择「否」会保留这些文件，方便以后还原。',
              mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
      DelTree(ExpandConstant('{localappdata}\dupfind'), True, True, True);
  end;
end;
