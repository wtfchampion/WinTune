# WinTune Studio

**WinTune Studio 3.0** is a Windows optimization suite with a modern PyQt5 interface. It combines system monitoring, safe Windows tweaks, app and startup debloating, cleanup, service management, drive maintenance, system health checks, benchmarking, and reversible snapshots in one application.

WinTune is designed for Windows. It can relaunch itself with administrator privileges and can run without a visible console window.

> [!WARNING]
> Optimization tools modify system settings and may remove applications or files. Read the descriptions for each action, review the selected changes, and create a snapshot before applying destructive or advanced changes.

## Features

- **Live dashboard** - CPU, memory, disk usage, uptime, process count, startup items, boot time, network latency, and system information.
- **Benchmarking** - Captures a before/after system snapshot and compares results across runs.
- **Performance tweaks** - Menu animations, startup delay, shutdown timeouts, transparency, Game Mode, Game DVR, multimedia scheduling, power plans, hibernation, and pagefile settings.
- **Privacy and shell controls** - Telemetry, advertising, web search, Copilot/AI features, Activity History, taskbar items, and the classic Windows context menu.
- **Network tools** - DNS cache flushing, TCP auto-tuning, DNS provider switching, and Delivery Optimization controls.
- **Debloating** - Lists apps and components that are actually installed, so unrelated entries are not offered for removal.
- **Startup management** - Enables or disables registry and startup-folder entries through the same mechanism used by Task Manager.
- **Disk cleanup** - Temporary files, thumbnail caches, Windows Update caches, browser caches, error reports, logs, the Recycle Bin, and other reclaimable locations.
- **Service management** - Shows existing optional Windows services and supports disabling selected entries.
- **Drive maintenance** - Detects fixed drives and runs TRIM for SSDs or defragmentation for HDDs.
- **System health** - Runs System File Checker, DISM RestoreHealth, and an online `chkdsk` scan.
- **Snapshots and restore** - Exported registry branches, journaled registry changes, Windows restore points, and restoration of saved power, service, DNS, pagefile, telemetry-task, and similar settings.
- **GUI-only operation** - Internal subprocesses are hidden and the application can relaunch with `pythonw.exe` or as a no-console PyInstaller build.

## Requirements

- Windows 10 or Windows 11
- Python 3.8 or newer
- Administrator privileges for optimization actions
- PyQt5

Some features depend on Windows components such as PowerShell, `powercfg`, `dism`, `sfc`, `chkdsk`, and `Optimize-Volume`.

## Installation

Clone the repository and install PyQt5:

```powershell
git clone <repository-url>
cd WinTune
python -m pip install PyQt5
```

## Running

Run the source application:

```powershell
python main.py
```

To launch without a console window, use:

```powershell
pythonw.exe main.py
```

On systems where administrator access is unavailable, WinTune requests elevation through Windows User Account Control. Restart the PC where requested because some Explorer, sign-out, service, power, hibernation, and drive changes require a restart or sign-out to take full effect.

## Building an executable

Install PyInstaller and build a GUI-only, administrator-aware executable:

```powershell
python -m pip install pyinstaller
pyinstaller --noconsole --uac-admin --onefile --icon=logo.ico --add-data "logo.png;." --name WinTune main.py
```

The supplied `logo.png` is bundled for the application interface and window icon, while
`logo.ico` sets the executable icon. The output is placed at `dist\WinTune.exe`.

## Usage

1. Open the application and allow the elevation prompt if Windows requests it.
2. Review the live dashboard and run a benchmark for a baseline.
3. Visit the desired page: **Tweaks**, **Debloat**, **Startup**, **Cleanup**, **Services**, or **Maintenance**.
4. Select only the changes you understand.
5. Open **Backups** and create or verify a snapshot.
6. Choose **Apply Changes**, review the confirmation dialog, and run the selected operations.
7. Use **Restore** in the Backups page if a journaled setting needs to be reverted.

WinTune can also create a Windows restore point before applying changes. Snapshot data, including crash logs, is stored under:

```text
%USERPROFILE%\Documents\WinTuneBackups
```

If Documents is unavailable, WinTune uses the Local AppData directory instead.

## Safety and limitations

- Registry values and supported system settings are recorded in a per-operation journal.
- Removing applications, OneDrive, Edge, or cleanup files cannot be reversed by WinTune's snapshot mechanism.
- Windows and third-party updates may restore previously disabled features.
- Some changes are edition-, hardware-, or policy-dependent.
- Changing or disabling hibernation, pagefile settings, Windows services, DNS settings, or scheduled tasks can affect system behavior.
- Cleanup operations skip reparse points and in-use files where applicable, but browser cache selection should still be reviewed before use.

Always confirm that the selected operations match the intended configuration.

## Project structure

The repository is intentionally delivered as a small single-file application:

```text
main.py    Application, PyQt5 interface, system scanners, tweak actions, and snapshot logic
logo.png  Application logo used in the interface and window icon
logo.ico  Windows executable icon
LICENSE    Apache License 2.0
README.md  Project documentation
```

## Development

WinTune has no separate build system or test suite in the repository. Changes can be checked by starting the application on Windows and exercising the affected page.

For source syntax validation:

```powershell
python -m compileall main.py
```

For UI diagnostics, run from an elevated terminal when possible:

```powershell
python main.py
```

## Contributing

Contributions are welcome. For substantial changes, open an issue or pull request with:

- The Windows version and build tested
- Whether the change requires administrator privileges
- The exact settings or files affected
- Rollback behavior
- Screenshots for UI changes

Keep operations conservative and preserve WinTune's journal/restore behavior.

## License

WinTune is licensed under the [Apache License 2.0](LICENSE).
