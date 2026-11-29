; Installer for DeckDisplay (Inno Setup 6). Built by build_windows.py, which passes
; AppVersion, SourceDir (the folder PyInstaller produced) and OutputDir.
;
; Besides the program it can set up the virtual display - the driver that makes Windows
; treat the Steam Deck as a separate second screen. The program does that itself
; ("DeckDisplay.exe --install-virtual-display"); the installer only runs it, with the
; administrator rights it already has.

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
MinVersion=10.0.17763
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
en.VirtualDisplay=Install the virtual display (Parsec driver, downloaded from Parsec), so that the Steam Deck is a separate second screen (recommended)
ru.VirtualDisplay=Установить виртуальный дисплей (драйвер Parsec, скачивается с сервера Parsec), чтобы Steam Deck стал отдельным вторым экраном (рекомендуется)
en.DesktopIcon=Create a shortcut on the desktop
ru.DesktopIcon=Создать ярлык на рабочем столе
en.InstallingVirtualDisplay=Downloading and installing the Parsec virtual display driver...
ru.InstallingVirtualDisplay=Скачивается и устанавливается драйвер виртуального дисплея Parsec...
en.StartProgram=Start DeckDisplay
ru.StartProgram=Запустить DeckDisplay

[Tasks]
Name: "virtualdisplay"; Description: "{cm:VirtualDisplay}"
Name: "desktopicon"; Description: "{cm:DesktopIcon}"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\DeckDisplay"; Filename: "{app}\DeckDisplay.exe"
Name: "{autodesktop}\DeckDisplay"; Filename: "{app}\DeckDisplay.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\DeckDisplay.exe"; Parameters: "--install-virtual-display --log-file ""{app}\virtual-display.log"""; \
    StatusMsg: "{cm:InstallingVirtualDisplay}"; Flags: runhidden waituntilterminated; Tasks: virtualdisplay
Filename: "{app}\DeckDisplay.exe"; Description: "{cm:StartProgram}"; Flags: nowait postinstall skipifsilent runasoriginaluser

[UninstallRun]
; Takes the virtual display away again - but only if this program installed it.
Filename: "{app}\DeckDisplay.exe"; Parameters: "--remove-virtual-display --log-file ""{app}\virtual-display.log"""; \
    Flags: runhidden waituntilterminated; RunOnceId: "RemoveVirtualDisplay"

[UninstallDelete]
Type: files; Name: "{app}\virtual-display.log"
