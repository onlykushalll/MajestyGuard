#ifndef BundleRoot
  #define BundleRoot "..\dist\MajestyGuard"
#endif
#ifndef BundleCompression
  #define BundleCompression "lzma2"
#endif

[Setup]
AppId={{4F4B2A97-2C2B-4F4A-930E-D1CDE2DC90D3}
AppName=MajestyGuard
AppVersion=0.1.20
VersionInfoVersion=0.1.20.0
AppPublisher=MajestyGuard
DefaultDirName={localappdata}\Programs\MajestyGuard
DefaultGroupName=MajestyGuard
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64os
MinVersion=10.0.22000
AppMutex=Local\MajestyGuardControlCenter,Global\MajestyGuardDaemon,Global\MajestyGuardMonitor,Local\MajestyGuardUI,Local\MajestyGuardEnrollment
CloseApplications=no
RestartApplications=no
OutputDir=..\dist\installer
OutputBaseFilename=MajestyGuard-Setup
#ifdef PatchFromVersion
DisableDirPage=yes
#endif
Compression={#BundleCompression}
SolidCompression=yes
WizardStyle=modern
#ifdef BrandIcon
SetupIconFile={#BrandIcon}
#endif
UninstallDisplayIcon={app}\MajestyGuard\MajestyGuard.exe

[Files]
#ifdef PatchFromVersion
Source: "{#ReuseManifest}"; Flags: dontcopy
#endif
Source: "{#BundleRoot}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

#ifndef PatchFromVersion
[Tasks]
Name: "startup"; Description: "Start MajestyGuard when I sign in"; Flags: unchecked

[Icons]
Name: "{autoprograms}\MajestyGuard"; Filename: "{app}\MajestyGuard\MajestyGuard.exe"
Name: "{userstartup}\MajestyGuard"; Filename: "{app}\MajestyGuard\MajestyGuard.exe"; Parameters: "--background"; Tasks: startup; WorkingDir: "{app}\MajestyGuard"

[InstallDelete]
Type: files; Name: "{userstartup}\MajestyGuard.lnk"; Tasks: not startup; Check: RemoveStartupShortcut
#endif

[Code]
#ifndef PatchFromVersion
function RemoveStartupShortcut(): Boolean;
var
  I: Integer;
  Arg: String;
begin
  Result := not WizardSilent;
  for I := 1 to ParamCount do
  begin
    Arg := Lowercase(ParamStr(I));
    if (Pos('/tasks=', Arg) = 1) or
       ((Pos('/mergetasks=', Arg) = 1) and (Pos('!startup', Arg) > 0)) then
      Result := True;
  end;
end;
#endif
#ifdef PatchFromVersion
function MatchesHash(Path, Expected: String): Boolean;
begin
  Result := False;
  if FileExists(Path) then
    Result := CompareText(GetSHA256OfFile(Path), Expected) = 0;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Key, PreviousDir, Version, Target: String;
  Reused: TArrayOfString;
  I: Integer;
begin
  Result := 'This small update requires the matching MajestyGuard {#PatchFromVersion} installation. Use the full setup instead.';
  Key := 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{4F4B2A97-2C2B-4F4A-930E-D1CDE2DC90D3}_is1';
  if not RegQueryStringValue(HKCU, Key, 'DisplayVersion', Version) then
    Exit;
  if Version <> '{#PatchFromVersion}' then
    Exit;
  if not RegQueryStringValue(HKCU, Key, 'InstallLocation', PreviousDir) then
    Exit;
  Target := AddBackslash(ExpandConstant('{app}'));
  if (PreviousDir = '') or (CompareText(AddBackslash(PreviousDir), Target) <> 0) then
    Exit;
  try
    Result := 'A required file is missing or changed. Use the full MajestyGuard setup to repair this installation.';
    ExtractTemporaryFile('reuse.sha256');
    if not LoadStringsFromFile(ExpandConstant('{tmp}\reuse.sha256'), Reused) then
      Exit;
    if GetArrayLength(Reused) = 0 then
      Exit;
    for I := 0 to GetArrayLength(Reused) - 1 do
      if (Length(Reused[I]) < 66) or
         not MatchesHash(Target + Copy(Reused[I], 66, Length(Reused[I])), Copy(Reused[I], 1, 64)) then
        Exit;
    if MatchesHash(Target + 'MajestyGuard\MajestyGuard.exe', '{#PatchCenterSHA256}') and
       MatchesHash(Target + 'MajestyGuardDaemon\MajestyGuardDaemon.exe', '{#PatchDaemonSHA256}') and
       MatchesHash(Target + 'MajestyGuardUI\MajestyGuardUI.exe', '{#PatchUI_SHA256}') then
      Result := '';
  except
    Log('Could not verify the previous release files.');
  end;
end;
#endif

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  RemoveData: Integer;
  DataDirectory: String;
begin
  if (CurUninstallStep <> usPostUninstall) or UninstallSilent then
    Exit;
  DataDirectory := ExpandConstant('{localappdata}\MajestyGuard');

  if not DirExists(DataDirectory) then
    Exit;

  RemoveData := MsgBox(
    'Remove enrollment and diagnostic data?' + #13#10 + #13#10 +
    'This removes embeddings_v2.npy, biometric.mgd, settings, and local logs. ' +
    'Choose No to preserve enrollment for a future reinstall.',
    mbConfirmation,
    MB_YESNO or MB_DEFBUTTON2
  );
  if RemoveData = IDYES then
    DelTree(DataDirectory, True, True, True);
end;
