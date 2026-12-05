[Setup]
AppId={{B8C24E17-6E4A-4B61-A5A3-5F84F2D19A20}}
AppName=ClipCanvas
AppVersion={#MyAppVersion}
AppVerName=ClipCanvas {#MyAppVersion}
AppPublisher=ClipCanvas Contributors
AppPublisherURL=https://github.com/lixonic/clipcanvas
DefaultDirName={autopf}\ClipCanvas
DefaultGroupName=ClipCanvas
AllowNoIcons=yes
LicenseFile={#SourceDir}\LICENSE
OutputDir={#OutputDir}
OutputBaseFilename=ClipCanvas-{#MyAppVersion}-Setup-x64
SetupIconFile={#IconFile}
UninstallDisplayIcon={app}\ClipCanvas.exe
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ChangesAssociations=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\ClipCanvas"; Filename: "{app}\ClipCanvas.exe"; IconFilename: "{app}\ClipCanvas.exe"
Name: "{group}\Uninstall ClipCanvas"; Filename: "{uninstallexe}"
Name: "{autodesktop}\ClipCanvas"; Filename: "{app}\ClipCanvas.exe"; IconFilename: "{app}\ClipCanvas.exe"; Tasks: desktopicon

[Registry]
Root: HKA; Subkey: "Software\Classes\.clip"; ValueType: string; ValueName: ""; ValueData: "ClipCanvas.Project"; Flags: uninsdeletevalue
Root: HKA; Subkey: "Software\Classes\.clip\OpenWithProgids"; ValueType: string; ValueName: "ClipCanvas.Project"; ValueData: ""; Flags: uninsdeletevalue
Root: HKA; Subkey: "Software\Classes\.clipcanvas"; ValueType: string; ValueName: ""; ValueData: "ClipCanvas.Project"; Flags: uninsdeletevalue
Root: HKA; Subkey: "Software\Classes\.clipcanvas\OpenWithProgids"; ValueType: string; ValueName: "ClipCanvas.Project"; ValueData: ""; Flags: uninsdeletevalue
Root: HKA; Subkey: "Software\Classes\ClipCanvas.Project"; ValueType: string; ValueName: ""; ValueData: "ClipCanvas Project"; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\ClipCanvas.Project\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: "{app}\ClipCanvas.exe,0"
Root: HKA; Subkey: "Software\Classes\ClipCanvas.Project\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\ClipCanvas.exe"" ""%1"""

[Run]
Filename: "{app}\ClipCanvas.exe"; Description: "{cm:LaunchProgram,ClipCanvas}"; Flags: nowait postinstall skipifsilent
