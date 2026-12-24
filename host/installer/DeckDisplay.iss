; Installer for DeckDisplay (Inno Setup 6). Built by build_windows.py, which passes
; AppVersion, SourceDir (the folder PyInstaller produced) and OutputDir.
;
; Besides the program, the installer can optionally install MttVDD (for Extend mode only;
; Mirror needs no driver). The task is opt-in (unchecked by default, asked again on update).
; When selected, it runs "DeckDisplay.exe --install-virtual-display" with the administrator
; rights setup already has. Uninstall removes only the MttVDD device owned by DeckDisplay.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#ifndef SourceDir
  #define SourceDir "..\dist\DeckDisplay"
#endif
#ifndef OutputDir
  #define OutputDir "..\dist"
#endif

[Setup]
AppId={{6B1F3C52-7B0A-4E0B-9D5C-DECCD15B1A20}
AppName=DeckDisplay
AppVersion={#AppVersion}
AppVerName=DeckDisplay {#AppVersion}
AppPublisher=DeckDisplay Project
AppPublisherURL=https://github.com/Roskud/steamdeck-display
AppSupportURL=https://github.com/Roskud/steamdeck-display/issues
AppUpdatesURL=https://github.com/Roskud/steamdeck-display/releases
VersionInfoVersion={#AppVersion}.0
DefaultDirName={autopf}\DeckDisplay
DisableProgramGroupPage=yes
DisableDirPage=auto
DisableReadyPage=no
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.19041
OutputDir={#OutputDir}
OutputBaseFilename=DeckDisplay-Setup-x64
SetupIconFile=..\deckdisplay_host\assets\icon.ico
UninstallDisplayIcon={app}\DeckDisplay.exe
UninstallDisplayName=DeckDisplay
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ShowLanguageDialog=auto
SetupLogging=yes
; The program holds this mutex while it runs: Setup asks to close it before replacing files.
AppMutex=DeckDisplay.SingleInstance
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "en"; MessagesFile: "compiler:Default.isl"
Name: "ru"; MessagesFile: "compiler:Languages\Russian.isl"

[CustomMessages]
en.DesktopIcon=Create a shortcut on the desktop
ru.DesktopIcon=Создать ярлык на рабочем столе
en.InstallVirtualDisplay=Install the MttVDD driver for Extend mode
ru.InstallVirtualDisplay=Установить драйвер MttVDD для режима «Расширить»
en.InstallingVirtualDisplay=Installing the MttVDD virtual display driver...
ru.InstallingVirtualDisplay=Устанавливается драйвер виртуального дисплея MttVDD...
en.StartProgram=Start DeckDisplay
ru.StartProgram=Запустить DeckDisplay
en.VirtualDisplayFailed=MttVDD could not be installed. See virtual-display.log in the DeckDisplay folder. No trusted certificates or Windows security settings were changed.
ru.VirtualDisplayFailed=Не удалось установить MttVDD. См. virtual-display.log в папке DeckDisplay. Доверенные сертификаты и настройки безопасности Windows не изменялись.

[Tasks]
Name: "desktopicon"; Description: "{cm:DesktopIcon}"
; Require a new explicit choice on updates; preserve other saved tasks.
Name: "vdd"; Description: "{cm:InstallVirtualDisplay}"; Flags: unchecked checkedonce

[InstallDelete]
Type: files; Name: "{app}\ffmpeg.exe"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\DeckDisplay"; Filename: "{app}\DeckDisplay.exe"
Name: "{autodesktop}\DeckDisplay"; Filename: "{app}\DeckDisplay.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\DeckDisplay.exe"; Description: "{cm:StartProgram}"; Flags: nowait postinstall skipifsilent runasoriginaluser unchecked

[Code]
procedure CurStepChanged(CurStep: TSetupStep);
var
  ResultCode: Integer;
  Parameters: String;
begin
  if (CurStep <> ssPostInstall) or (not WizardIsTaskSelected('vdd')) then
    exit;
  WizardForm.StatusLabel.Caption := CustomMessage('InstallingVirtualDisplay');
  Parameters := '--install-virtual-display --log-file "' +
    ExpandConstant('{app}\virtual-display.log') + '"';
  if (not Exec(ExpandConstant('{app}\DeckDisplay.exe'), Parameters, '',
       SW_HIDE, ewWaitUntilTerminated, ResultCode)) or (ResultCode <> 0) then
    RaiseException(CustomMessage('VirtualDisplayFailed'));
end;

[UninstallRun]
; Removes only the exact MttVDD device instance created by DeckDisplay.
Filename: "{app}\DeckDisplay.exe"; Parameters: "--remove-virtual-display --log-file ""{app}\virtual-display.log"""; \
    Flags: runhidden waituntilterminated; RunOnceId: "RemoveVirtualDisplay"

[UninstallDelete]
Type: files; Name: "{app}\virtual-display.log"
