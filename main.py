# -*- coding: utf-8 -*-
"""
WinTune Studio 3.0
Windows optimization suite (PyQt5).

Highlights
- GUI first: benchmark results, scan results and status are shown inside the app.
  The log panel is only a log.
- Detects what is really installed (apps, services, startup items, drives,
  cleanup targets) and only offers those.
- Every registry change is journaled, so a snapshot can truly roll it back.
- Runs without any console window (hidden subprocesses + pythonw relaunch).

Save as .pyw (or build with PyInstaller --noconsole --uac-admin) for a
completely terminal-free launch.
"""
from __future__ import annotations

import base64
import ctypes
import datetime as _dt
import fnmatch
import json
import os
import platform
import re
import shutil
import socket
import statistics
import stat as _stat
import subprocess
import sys
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

try:
    import winreg
except ImportError:  # keeps the module importable off-Windows (tests only)
    winreg = None

from PyQt5.QtCore import (
    QObject, QPointF, QPropertyAnimation, QRectF, QSize, Qt, QThread, QTimer,
    pyqtProperty, pyqtSignal,
)
from PyQt5.QtGui import (
    QBrush, QColor, QFont, QIcon, QLinearGradient, QPainter, QPen, QPixmap,
)
from PyQt5.QtWidgets import (
    QAbstractButton, QApplication, QButtonGroup, QComboBox, QDialog, QFrame,
    QGridLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow,
    QProgressBar, QPushButton, QScrollArea, QSizePolicy, QStackedWidget,
    QTableWidget, QTableWidgetItem, QTextEdit, QVBoxLayout, QWidget,
)

APP_NAME = "WinTune Studio"
APP_VERSION = "3.0"
IS_WIN = os.name == "nt"
CREATE_NO_WINDOW = 0x08000000


def resource_path(name: str) -> Path:
    bundle_dir = getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)
    return Path(bundle_dir) / name


def _backup_root() -> Path:
    candidates = [
        Path.home() / "Documents" / "WinTuneBackups",
        Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "WinTuneBackups",
    ]
    for c in candidates:
        try:
            c.mkdir(parents=True, exist_ok=True)
            return c
        except OSError:
            continue
    return candidates[-1]


BACKUP_ROOT = _backup_root()
LOG_FILE = BACKUP_ROOT / "wintune.log"

REG_SZ, REG_EXPAND_SZ, REG_BINARY, REG_DWORD, REG_MULTI_SZ = 1, 2, 3, 4, 7


# ----------------------------------------------------------------------
# Process helpers (always hidden, never flash a console window)
# ----------------------------------------------------------------------
def _hidden_kwargs() -> dict:
    if not IS_WIN:
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    return {"startupinfo": si, "creationflags": CREATE_NO_WINDOW}


def _oem_encoding() -> str:
    try:
        return f"cp{ctypes.windll.kernel32.GetOEMCP()}"
    except Exception:
        return "utf-8"


def run_cmd(cmd, timeout=120, encoding=None):
    """Run a command without a window. Returns (returncode, stdout, stderr)."""
    enc = encoding or _oem_encoding()
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout,
                              shell=False, **_hidden_kwargs())
        out = (proc.stdout or b"").decode(enc, errors="replace").replace("\x00", "").strip()
        err = (proc.stderr or b"").decode(enc, errors="replace").replace("\x00", "").strip()
        return proc.returncode, out, err
    except subprocess.TimeoutExpired:
        return -1, "", "Command timed out."
    except Exception as e:  # noqa: BLE001
        return -1, "", str(e)


PS_PREAMBLE = ("$ProgressPreference='SilentlyContinue';"
               "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;")


def run_powershell(script: str, timeout=240):
    """Run PowerShell via -EncodedCommand (no quoting problems, no window)."""
    encoded = base64.b64encode((PS_PREAMBLE + script).encode("utf-16-le")).decode("ascii")
    cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
           "-WindowStyle", "Hidden", "-EncodedCommand", encoded]
    return run_cmd(cmd, timeout=timeout, encoding="utf-8")


def ps_try(body: str, timeout=240) -> Tuple[bool, str]:
    """Run PowerShell body with strict error handling. Returns (ok, message)."""
    script = ("$ErrorActionPreference='Stop'; try { " + body +
              "; 'WT_OK' } catch { 'WT_FAIL: ' + $_.Exception.Message }")
    rc, out, err = run_powershell(script, timeout=timeout)
    if "WT_OK" in out:
        return True, ""
    msg = out.split("WT_FAIL:")[-1].strip() if "WT_FAIL:" in out else (err or out or f"exit code {rc}")
    return False, msg.splitlines()[0] if msg else "unknown error"


def ps_json(script: str, timeout=240):
    rc, out, _ = run_powershell(script, timeout=timeout)
    out = out.strip()
    if not out:
        return None
    try:
        return json.loads(out)
    except ValueError:
        # tolerate stray lines before the JSON payload
        for i, ch in enumerate(out):
            if ch in "[{":
                try:
                    return json.loads(out[i:])
                except ValueError:
                    break
    return None


def ps_q(s: str) -> str:
    """Escape for a single-quoted PowerShell string."""
    return str(s).replace("'", "''")


def as_list(x) -> list:
    if x is None:
        return []
    return x if isinstance(x, list) else [x]


def fmt_bytes(n: float) -> str:
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} TB"


# ----------------------------------------------------------------------
# Environment info
# ----------------------------------------------------------------------
def is_windows() -> bool:
    return platform.system().lower() == "windows"


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def win_build() -> int:
    try:
        return int(sys.getwindowsversion().build)
    except Exception:
        return 0


def is_win11() -> bool:
    return win_build() >= 22000


def has_battery() -> bool:
    """True on laptops / tablets (a battery is present)."""
    if not IS_WIN:
        return False

    class SPS(ctypes.Structure):
        _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                    ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                    ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]
    s = SPS()
    try:
        if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(s)):
            return not (s.BatteryFlag & 128) and s.BatteryFlag != 255
    except Exception:
        pass
    return False


def os_label() -> str:
    b = win_build()
    return f"Windows {'11' if b >= 22000 else '10'}  (build {b})"


def cpu_name() -> str:
    r = Reg.read("HKLM", r"HARDWARE\DESCRIPTION\System\CentralProcessor\0", "ProcessorNameString")
    return re.sub(r"\s+", " ", str(r[0])).strip() if r else platform.processor() or "Unknown CPU"


# ----------------------------------------------------------------------
# Registry access (winreg, 64-bit view) + change journal
# ----------------------------------------------------------------------
def _hive(name):
    return {"HKCU": winreg.HKEY_CURRENT_USER, "HKLM": winreg.HKEY_LOCAL_MACHINE}[name]


class Reg:
    @staticmethod
    def read(hive, path, name):
        try:
            with winreg.OpenKey(_hive(hive), path, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
                data, kind = winreg.QueryValueEx(k, name)
                return data, kind
        except OSError:
            return None

    @staticmethod
    def write(hive, path, name, data, kind=REG_DWORD):
        with winreg.CreateKeyEx(_hive(hive), path, 0,
                                winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY) as k:
            winreg.SetValueEx(k, name, 0, kind, data)

    @staticmethod
    def delete_value(hive, path, name):
        try:
            with winreg.OpenKey(_hive(hive), path, 0,
                                winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY) as k:
                winreg.DeleteValue(k, name)
        except OSError:
            pass

    @staticmethod
    def key_exists(hive, path) -> bool:
        try:
            with winreg.OpenKey(_hive(hive), path, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY):
                return True
        except OSError:
            return False

    @staticmethod
    def delete_tree(hive, path):
        try:
            with winreg.OpenKey(_hive(hive), path, 0,
                                winreg.KEY_READ | winreg.KEY_WRITE | winreg.KEY_WOW64_64KEY) as k:
                while True:
                    try:
                        sub = winreg.EnumKey(k, 0)
                    except OSError:
                        break
                    Reg.delete_tree(hive, path + "\\" + sub)
            winreg.DeleteKeyEx(_hive(hive), path, winreg.KEY_WOW64_64KEY, 0)
        except OSError:
            pass

    @staticmethod
    def list_values(hive, path) -> List[Tuple[str, object, int]]:
        out = []
        try:
            with winreg.OpenKey(_hive(hive), path, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
                i = 0
                while True:
                    try:
                        out.append(winreg.EnumValue(k, i))
                        i += 1
                    except OSError:
                        break
        except OSError:
            pass
        return out


def _ser(kind, data):
    if kind == REG_BINARY:
        return bytes(data).hex()
    if kind == REG_MULTI_SZ:
        return list(data)
    return data


def _de(kind, data):
    if kind == REG_BINARY:
        return bytes.fromhex(data)
    return data


class Journal:
    """Records the previous state of everything we touch so it can be reverted."""

    def __init__(self, path: Path):
        self.path = path
        self.entries: List[dict] = []
        self.state: dict = {}
        self._seen = set()

    def save(self):
        try:
            self.path.write_text(json.dumps({"entries": self.entries, "state": self.state},
                                            indent=2), encoding="utf-8")
        except OSError:
            pass

    @classmethod
    def load(cls, path: Path) -> "Journal":
        j = cls(path)
        data = json.loads(path.read_text(encoding="utf-8"))
        j.entries = data.get("entries", [])
        j.state = data.get("state", {})
        return j

    def set_value(self, hive, path, name, data, kind=REG_DWORD):
        key = (hive, path.lower(), name.lower())
        if key not in self._seen:
            prev = Reg.read(hive, path, name)
            self.entries.append({
                "op": "value", "hive": hive, "path": path, "name": name,
                "existed": prev is not None,
                "kind": prev[1] if prev else None,
                "data": _ser(prev[1], prev[0]) if prev else None,
            })
            self._seen.add(key)
        Reg.write(hive, path, name, data, kind)
        self.save()

    def ensure_key(self, hive, path):
        key = (hive, path.lower(), "<key>")
        if key not in self._seen:
            self.entries.append({"op": "key", "hive": hive, "path": path,
                                 "existed": Reg.key_exists(hive, path)})
            self._seen.add(key)
            self.save()

    def undo_registry(self, log) -> Tuple[int, int]:
        ok = bad = 0
        for e in reversed(self.entries):
            try:
                if e["op"] == "value":
                    if e["existed"]:
                        Reg.write(e["hive"], e["path"], e["name"], _de(e["kind"], e["data"]), e["kind"])
                    else:
                        Reg.delete_value(e["hive"], e["path"], e["name"])
                elif e["op"] == "key" and not e["existed"]:
                    Reg.delete_tree(e["hive"], e["path"])
                ok += 1
            except OSError as ex:
                bad += 1
                log(f"[WARN] Could not revert {e.get('path')}\\{e.get('name', '')}: {ex}")
        return ok, bad


# ----------------------------------------------------------------------
# Services
# ----------------------------------------------------------------------
_START_MAP = {2: "auto", 3: "demand", 4: "disabled"}


def service_info(name: str) -> Optional[dict]:
    """None if the service does not exist on this PC."""
    base = rf"SYSTEM\CurrentControlSet\Services\{name}"
    r = Reg.read("HKLM", base, "Start")
    if r is None:
        return None
    raw = int(r[0])
    delayed = (Reg.read("HKLM", base, "DelayedAutostart") or (0,))[0] == 1
    start = "delayed-auto" if raw == 2 and delayed else _START_MAP.get(raw, "other")
    return {"start": start, "raw": raw}


def service_running(name: str) -> bool:
    rc, out, _ = run_cmd(["sc", "query", name], timeout=15)
    return "RUNNING" in out


# ----------------------------------------------------------------------
# System metrics
# ----------------------------------------------------------------------
class _FT(ctypes.Structure):
    _fields_ = [("lo", ctypes.c_uint32), ("hi", ctypes.c_uint32)]


class CpuSampler:
    def __init__(self):
        self._last = self._read()

    @staticmethod
    def _read():
        if not IS_WIN:
            return 0, 0
        idle, kern, user = _FT(), _FT(), _FT()
        ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user))
        v = lambda x: (x.hi << 32) | x.lo  # noqa: E731
        return v(idle), v(kern) + v(user)

    def sample(self) -> float:
        idle, total = self._read()
        pi, pt = self._last
        self._last = (idle, total)
        dt, di = total - pt, idle - pi
        if dt <= 0:
            return 0.0
        return max(0.0, min(100.0, (1.0 - di / dt) * 100.0))


class SystemMetrics:
    @staticmethod
    def memory():
        class MEMSTAT(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        st = MEMSTAT()
        st.dwLength = ctypes.sizeof(MEMSTAT)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
        total = int(st.ullTotalPhys // (1024 * 1024))
        avail = int(st.ullAvailPhys // (1024 * 1024))
        return {"total_mb": total, "used_mb": max(0, total - avail), "avail_mb": avail,
                "usage_pct": float(st.dwMemoryLoad)}

    @staticmethod
    def disk():
        drive = os.environ.get("SystemDrive", "C:") + "\\"
        try:
            total, used, free = shutil.disk_usage(drive)
            return {"total_gb": round(total / 1024 ** 3, 2), "used_gb": round(used / 1024 ** 3, 2),
                    "free_gb": round(free / 1024 ** 3, 2),
                    "used_pct": round(used / total * 100, 1) if total else 0.0}
        except OSError:
            return {"total_gb": 0, "used_gb": 0, "free_gb": 0, "used_pct": 0.0}

    @staticmethod
    def process_count() -> int:
        try:
            arr = (ctypes.c_ulong * 8192)()
            needed = ctypes.c_ulong()
            ctypes.windll.psapi.EnumProcesses(ctypes.byref(arr), ctypes.sizeof(arr), ctypes.byref(needed))
            return needed.value // ctypes.sizeof(ctypes.c_ulong)
        except Exception:
            return 0

    @staticmethod
    def uptime_text() -> str:
        try:
            ms = ctypes.windll.kernel32.GetTickCount64()
            ms = int(ms)
        except Exception:
            return "-"
        s = ms // 1000
        d, s = divmod(s, 86400)
        h, s = divmod(s, 3600)
        m = s // 60
        return (f"{d}d " if d else "") + f"{h}h {m}m"

    @staticmethod
    def latency_ms() -> Optional[float]:
        """Median TCP connect time to a public anycast host (3 samples)."""
        samples = []
        for host in ("1.1.1.1", "8.8.8.8"):
            for _ in range(3):
                try:
                    t0 = time.perf_counter()
                    with socket.create_connection((host, 443), timeout=2.0):
                        pass
                    samples.append((time.perf_counter() - t0) * 1000.0)
                except OSError:
                    pass
            if samples:
                break
        return round(statistics.median(samples), 1) if samples else None

    @staticmethod
    def ui_index() -> float:
        """0-100 index of how many UI-latency tweaks are active (parsed from the registry)."""
        score = 40.0
        r = Reg.read("HKCU", r"Control Panel\Desktop", "MenuShowDelay")
        if r and str(r[0]).isdigit() and int(r[0]) <= 20:
            score += 20
        r = Reg.read("HKCU", r"Control Panel\Desktop", "MinAnimate")
        if r and str(r[0]) == "0":
            score += 15
        r = Reg.read("HKCU", r"Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced", "TaskbarAnimations")
        if r and int(r[0]) == 0:
            score += 15
        r = Reg.read("HKCU", r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize", "EnableTransparency")
        if r and int(r[0]) == 0:
            score += 10
        return min(100.0, score)

    @staticmethod
    def last_boot_seconds() -> Optional[float]:
        body = ("$e = Get-WinEvent -FilterHashtable @{LogName='Microsoft-Windows-Diagnostics-Performance/Operational';Id=100} "
                "-MaxEvents 1 -ErrorAction SilentlyContinue; "
                "if ($e) { $x=[xml]$e.ToXml(); $d=$x.Event.EventData.Data | Where-Object Name -eq 'BootTime'; "
                "if ($d) { [math]::Round([double]$d.'#text'/1000,1) } }")
        rc, out, _ = run_powershell(body, timeout=40)
        try:
            return float(out.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return None

    @classmethod
    def capture(cls, include_boot=True) -> dict:
        sampler = CpuSampler()
        time.sleep(0.8)
        cpu = sampler.sample()
        return {
            "timestamp": _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "cpu_pct": round(cpu, 1),
            "ram": cls.memory(),
            "disk": cls.disk(),
            "process_count": cls.process_count(),
            "startup_count": sum(1 for e in enum_startup_entries() if e["enabled"]),
            "latency_ms": cls.latency_ms(),
            "ui_index": cls.ui_index(),
            "boot_s": cls.last_boot_seconds() if include_boot else None,
        }


def build_comparison(before: Optional[dict], after: dict) -> List[tuple]:
    """Rows of (label, before_text, after_text, change_text, verdict)."""
    def row(label, b, a, fmt, lower_better=True, suffix=""):
        if a is None:
            return (label, "-", "n/a", "", "neutral")
        a_t = fmt(a) + suffix
        if b is None:
            return (label, "-", a_t, "", "neutral")
        d = a - b
        if abs(d) < 1e-9:
            return (label, fmt(b) + suffix, a_t, "no change", "neutral")
        pct = (d / b * 100.0) if b else 0.0
        good = (d < 0) == lower_better
        sign = "+" if d > 0 else ""
        txt = f"{sign}{fmt(d)}{suffix}" + (f"  ({sign}{pct:.1f}%)" if b else "")
        return (label, fmt(b) + suffix, a_t, txt, "good" if good else "bad")

    g = (lambda d, *k: _dig(d, *k)) if before else (lambda d, *k: None)
    f1 = lambda v: f"{v:.1f}"  # noqa: E731
    f0 = lambda v: f"{v:.0f}"  # noqa: E731
    return [
        row("CPU load", g(before, "cpu_pct"), after["cpu_pct"], f1, True, " %"),
        row("RAM in use", g(before, "ram", "usage_pct"), after["ram"]["usage_pct"], f1, True, " %"),
        row("RAM used", g(before, "ram", "used_mb"), after["ram"]["used_mb"], f0, True, " MB"),
        row("Free disk space (system drive)", g(before, "disk", "free_gb"), after["disk"]["free_gb"], f1, False, " GB"),
        row("Running processes", g(before, "process_count"), after["process_count"], f0, True),
        row("Startup apps enabled", g(before, "startup_count"), after["startup_count"], f0, True),
        row("Network latency", g(before, "latency_ms"), after["latency_ms"], f1, True, " ms"),
        row("UI responsiveness index", g(before, "ui_index"), after["ui_index"], f0, False, " / 100"),
    ]


def _dig(d, *keys):
    for k in keys:
        if not isinstance(d, dict) or k not in d:
            return None
        d = d[k]
    return d


# ----------------------------------------------------------------------
# Startup items (what Task Manager's "Startup apps" tab shows)
# ----------------------------------------------------------------------
_RUN = r"Software\Microsoft\Windows\CurrentVersion\Run"
_APPR = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved"

STARTUP_KEEP = re.compile(
    r"securityhealth|defender|windows security|realtek|rtkaud|audio|nahimic|touchpad|synaptics|elan|"
    r"bluetooth|igfx|intel.*(graphics|management|rst)|nvidia|radeon|amd|wacom|vmware tools|virtualbox|"
    r"logi.*(options|setpoint)|hotkey|dolby", re.I)
STARTUP_SAFE = re.compile(
    r"teams|spotify|discord|steam|epicgames|onedrive|skype|adobe|acrobat|ccxprocess|creative cloud|zoom|"
    r"dropbox|googledrive|slack|itunes|ipod|jusched|msedge|microsoftedge|opera|ccleaner|utorrent|bittorrent|"
    r"cortana|yourphone|phone link|riotclient|battle\.net|origin|ubisoft|uplay|gog galaxy", re.I)


def enum_startup_entries() -> List[dict]:
    sources = [
        ("HKCU Run", "HKCU", _RUN, "HKCU", _APPR + r"\Run"),
        ("HKLM Run", "HKLM", _RUN, "HKLM", _APPR + r"\Run"),
        ("HKLM Run (32-bit)", "HKLM", r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Run",
         "HKLM", _APPR + r"\Run32"),
    ]
    entries: List[dict] = []
    for label, hive, path, ahive, apath in sources:
        for name, data, _kind in Reg.list_values(hive, path):
            entries.append({"id": f"{label}|{name}", "name": name, "command": str(data), "source": label,
                            "appr_hive": ahive, "appr": apath})
    folders = [
        ("Startup folder (user)", "HKCU", Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs/Startup"),
        ("Startup folder (all users)", "HKLM", Path(os.environ.get("PROGRAMDATA", "")) / "Microsoft/Windows/Start Menu/Programs/StartUp"),
    ]
    for label, ahive, folder in folders:
        try:
            if folder.is_dir():
                for f in folder.iterdir():
                    if f.is_file() and f.name.lower() != "desktop.ini":
                        entries.append({"id": f"{label}|{f.name}", "name": f.name, "command": str(f),
                                        "source": label, "appr_hive": ahive, "appr": _APPR + r"\StartupFolder"})
        except OSError:
            pass
    for e in entries:
        r = Reg.read(e["appr_hive"], e["appr"], e["name"])
        data = bytes(r[0]) if r and r[1] == REG_BINARY else b""
        e["enabled"] = not (data and (data[0] & 1))
        label = e["name"] + " " + e["command"]
        e["hint"] = "keep" if STARTUP_KEEP.search(label) else ("safe" if STARTUP_SAFE.search(label) else "review")
    return entries


def set_startup_state(ctx, entry: dict, enabled: bool) -> bool:
    if enabled:
        data = bytes([2, 0, 0, 0]) + bytes(8)
    else:
        ft = int((time.time() + 11644473600) * 10_000_000)
        data = bytes([3, 0, 0, 0]) + ft.to_bytes(8, "little")
    return ctx.reg(entry["appr_hive"], entry["appr"], entry["name"], data, REG_BINARY)


# ----------------------------------------------------------------------
# Bloatware catalog + detection (only what is installed is shown)
# ----------------------------------------------------------------------
def _app(id_, name, patterns, risk="safe", note=""):
    return {"id": id_, "name": name, "patterns": patterns, "risk": risk, "note": note}


BLOAT_CATALOG = [
    _app("cortana", "Cortana", ["Microsoft.549981C3F5F10"]),
    _app("copilot", "Microsoft Copilot", ["Microsoft.Copilot", "Microsoft.Windows.Ai.Copilot.Provider"],
         note="Can be reinstalled from the Store."),
    _app("widgets", "Widgets (Web Experience Pack)", ["MicrosoftWindows.Client.WebExperience"], "caution",
         "Removes the Widgets panel."),
    _app("teams", "Microsoft Teams (personal)", ["MicrosoftTeams", "MSTeams"]),
    _app("outlook_new", "New Outlook", ["Microsoft.OutlookForWindows"]),
    _app("devhome", "Dev Home", ["Microsoft.Windows.DevHome"]),
    _app("bingsearch", "Bing Search", ["Microsoft.BingSearch"]),
    _app("xbox", "Xbox & Gaming Apps", ["Microsoft.Xbox*", "Microsoft.GamingApp"], "caution",
         "Game Pass, Xbox sign-in and the Game Bar overlay stop working."),
    _app("yourphone", "Phone Link", ["Microsoft.YourPhone"]),
    _app("gethelp", "Get Help", ["Microsoft.GetHelp"]),
    _app("feedback", "Feedback Hub", ["Microsoft.WindowsFeedbackHub"]),
    _app("maps", "Windows Maps", ["Microsoft.WindowsMaps"]),
    _app("alarms", "Alarms & Clock", ["Microsoft.WindowsAlarms"], "caution", "Also contains timer and stopwatch."),
    _app("mail", "Mail & Calendar", ["microsoft.windowscommunicationsapps"]),
    _app("skype", "Skype", ["Microsoft.SkypeApp"]),
    _app("weather", "Bing Weather", ["Microsoft.BingWeather"]),
    _app("news", "Bing News", ["Microsoft.BingNews"]),
    _app("sports", "Bing Sports", ["Microsoft.BingSports"]),
    _app("finance", "Bing Finance", ["Microsoft.BingFinance"]),
    _app("tips", "Microsoft Tips", ["Microsoft.Getstarted"]),
    _app("3dviewer", "3D Viewer", ["Microsoft.Microsoft3DViewer"]),
    _app("paint3d", "Paint 3D", ["Microsoft.MSPaint"]),
    _app("print3d", "Print 3D", ["Microsoft.Print3D"]),
    _app("mixedreality", "Mixed Reality Portal", ["Microsoft.MixedReality.Portal"]),
    _app("groove", "Groove Music / Media Player", ["Microsoft.ZuneMusic"], "caution",
         "On Windows 11 this is the new Media Player app."),
    _app("movies", "Movies & TV", ["Microsoft.ZuneVideo"]),
    _app("solitaire", "Solitaire Collection", ["Microsoft.MicrosoftSolitaireCollection"]),
    _app("officehub", "Microsoft 365 (Office Hub)", ["Microsoft.MicrosoftOfficeHub"]),
    _app("onenote", "OneNote (Store app)", ["Microsoft.Office.OneNote"]),
    _app("camera", "Windows Camera", ["Microsoft.WindowsCamera"], "caution", "Webcams still work in other apps."),
    _app("recorder", "Voice Recorder", ["Microsoft.WindowsSoundRecorder"]),
    _app("stickynotes", "Sticky Notes", ["Microsoft.MicrosoftStickyNotes"]),
    _app("people", "Microsoft People", ["Microsoft.People"]),
    _app("powerautomate", "Power Automate", ["Microsoft.PowerAutomateDesktop"]),
    _app("clipchamp", "Clipchamp Video Editor", ["Clipchamp.Clipchamp"]),
    _app("quickassist", "Quick Assist", ["MicrosoftCorporationII.QuickAssist"], "caution",
         "Used for remote support sessions."),
    _app("todo", "Microsoft To Do", ["Microsoft.Todos"]),
    _app("snip", "Snip & Sketch", ["Microsoft.ScreenSketch"], "caution",
         "Also powers the Snipping Tool on Windows 11."),
    _app("family", "Microsoft Family", ["MicrosoftCorporationII.MicrosoftFamily"]),
    _app("journal", "Microsoft Journal", ["Microsoft.MicrosoftJournal"]),
    _app("whiteboard", "Microsoft Whiteboard", ["Microsoft.Whiteboard"]),
    _app("mobileplans", "Mobile Plans", ["Microsoft.OneConnect"]),
    _app("wallet", "Microsoft Wallet", ["Microsoft.Wallet"]),
    _app("tiktok", "TikTok", ["*TikTok*"]),
    _app("instagram", "Instagram", ["*Instagram*"]),
    _app("facebook", "Facebook", ["Facebook.Facebook"]),
    _app("twitter", "Twitter / X", ["*Twitter*"]),
    _app("spotify", "Spotify (Store promo)", ["SpotifyAB.SpotifyMusic"]),
    _app("netflix", "Netflix", ["*Netflix*"]),
    _app("disney", "Disney+", ["*Disney*"]),
    _app("prime", "Amazon Prime Video", ["*PrimeVideo*"]),
    _app("linkedin", "LinkedIn", ["*LinkedIn*"]),
    _app("candy", "Candy Crush", ["*CandyCrush*"]),
    _app("roblox", "Roblox", ["*ROBLOX*"]),
]

APPS_SCAN_PS = r"""
$ErrorActionPreference='SilentlyContinue'
$i = @(Get-AppxPackage -AllUsers | ForEach-Object { [pscustomobject]@{n=$_.Name; f=$_.PackageFullName; nr=[bool]$_.NonRemovable; fw=[bool]$_.IsFramework} })
$p = @(Get-AppxProvisionedPackage -Online | ForEach-Object { [pscustomobject]@{n=$_.DisplayName; f=$_.PackageName} })
ConvertTo-Json -InputObject ([pscustomobject]@{installed=$i; prov=$p}) -Depth 3 -Compress
"""


def match_bloat(installed: list, provisioned: list) -> List[dict]:
    """Return only catalog entries that exist on this PC, with exact package names."""
    found = []
    for item in BLOAT_CATALOG:
        pats = [p.lower() for p in item["patterns"]]

        def hit(name):
            n = (name or "").lower()
            return any(fnmatch.fnmatchcase(n, p) for p in pats)

        inst = [x for x in installed if not x.get("fw") and not x.get("nr") and hit(x.get("n"))]
        prov = [x for x in provisioned if hit(x.get("n"))]
        if inst or prov:
            e = dict(item)
            e["installed"] = sorted({x["f"] for x in inst})
            e["provisioned"] = sorted({x["f"] for x in prov})
            found.append(e)
    return found


def scan_installed_apps() -> List[dict]:
    data = ps_json(APPS_SCAN_PS, timeout=180)
    if not isinstance(data, dict):
        return []
    return match_bloat(as_list(data.get("installed")), as_list(data.get("prov")))


def onedrive_status() -> dict:
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    pf = [Path(os.environ.get("ProgramFiles", "")), Path(os.environ.get("ProgramFiles(x86)", ""))]
    present = (local / "Microsoft/OneDrive/OneDrive.exe").exists() or any(
        (p / "Microsoft OneDrive/OneDrive.exe").exists() for p in pf)
    docs = Reg.read("HKCU", r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders", "Personal")
    redirected = bool(docs and "onedrive" in str(docs[0]).lower())
    return {"present": present, "folders_redirected": redirected}


def edge_installed() -> bool:
    for base in (os.environ.get("ProgramFiles(x86)", ""), os.environ.get("ProgramFiles", "")):
        if base and (Path(base) / "Microsoft/Edge/Application/msedge.exe").exists():
            return True
    return False


# ----------------------------------------------------------------------
# Services catalog (only services that exist are shown)
# ----------------------------------------------------------------------
# advice: "recommended" | "situational" | "avoid"
SERVICE_CATALOG = [
    ("DiagTrack", "Connected User Experiences & Telemetry", "recommended",
     "Sends diagnostic data to Microsoft. Safe to disable."),
    ("dmwappushservice", "WAP Push Message Routing", "recommended", "Telemetry helper service."),
    ("WerSvc", "Windows Error Reporting", "recommended", "Uploads crash reports. Safe to disable."),
    ("diagnosticshub.standardcollector.service", "Diagnostics Hub Collector", "recommended",
     "Only used by developer diagnostics tools."),
    ("MapsBroker", "Downloaded Maps Manager", "recommended", "Only needed if you use offline maps."),
    ("WMPNetworkSvc", "Media Player Network Sharing", "recommended", "Only needed for DLNA media sharing."),
    ("RetailDemo", "Retail Demo Service", "recommended", "Store-demo mode only."),
    ("Fax", "Fax", "recommended", "Rarely used."),
    ("RemoteRegistry", "Remote Registry", "recommended", "Security hardening; nobody needs it at home."),
    ("lfsvc", "Geolocation Service", "situational", "Apps lose location access (Maps, Weather, Find My Device)."),
    ("Spooler", "Print Spooler", "situational",
     "Disable only if you never print. 'Print to PDF' also needs it."),
    ("bthserv", "Bluetooth Support", "situational", "Disable only if you never use Bluetooth devices."),
    ("XblAuthManager", "Xbox Live Auth Manager", "situational", "Breaks Xbox / Game Pass / some Store games sign-in."),
    ("XblGameSave", "Xbox Live Game Save", "situational", "Cloud saves for Xbox-enabled games."),
    ("XboxGipSvc", "Xbox Accessory Management", "situational", "Xbox controllers may stop working with extras."),
    ("XboxNetApiSvc", "Xbox Live Networking", "situational", "Xbox multiplayer networking."),
    ("wisvc", "Windows Insider Service", "situational", "Only needed in the Insider Program."),
    ("SysMain", "SysMain (Superfetch)", "avoid",
     "Tests show little or no gain on modern PCs; it improves app launch times. Only try it on an HDD with constant 100% disk."),
    ("WSearch", "Windows Search Indexer", "avoid",
     "Makes Start/Explorer search fast. Disabling usually slows search. Only for HDDs under heavy indexing load."),
]
TELEMETRY_SERVICES = ["DiagTrack", "dmwappushservice"]
OPTIMIZABLE_SERVICES = [s[0] for s in SERVICE_CATALOG]


def scan_services() -> List[dict]:
    out = []
    for name, title, advice, note in SERVICE_CATALOG:
        info = service_info(name)
        if info is None:
            continue
        out.append({"name": name, "title": title, "advice": advice, "note": note,
                    "start": info["start"], "running": service_running(name)})
    return out


# ----------------------------------------------------------------------
# Disk cleanup scanning / deleting (pure Python, never follows junctions)
# ----------------------------------------------------------------------
def _is_reparse(entry) -> bool:
    try:
        return bool(entry.stat(follow_symlinks=False).st_file_attributes & 0x400)
    except (OSError, AttributeError):
        try:
            return entry.is_symlink()
        except OSError:
            return False


def dir_size(path: Path, deadline: float = 25.0) -> int:
    total = 0
    t0 = time.time()
    stack = [str(path)]
    while stack:
        if time.time() - t0 > deadline:
            break
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for e in it:
                    try:
                        if _is_reparse(e):
                            continue
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        else:
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def purge_dir(path: str, stats: dict, globs: Optional[List[str]] = None):
    """Delete the *contents* of a directory (optionally only files matching globs)."""
    try:
        entries = list(os.scandir(path))
    except OSError:
        return
    for e in entries:
        try:
            if _is_reparse(e):
                if not globs:
                    try:
                        os.rmdir(e.path) if e.is_dir(follow_symlinks=False) else os.unlink(e.path)
                    except OSError:
                        pass
                continue
            if e.is_dir(follow_symlinks=False):
                if globs:
                    continue
                purge_dir(e.path, stats)
                try:
                    os.rmdir(e.path)
                except OSError:
                    pass
            else:
                if globs and not any(fnmatch.fnmatch(e.name.lower(), g.lower()) for g in globs):
                    continue
                size = e.stat(follow_symlinks=False).st_size
                try:
                    os.chmod(e.path, _stat.S_IWRITE)
                except OSError:
                    pass
                try:
                    os.unlink(e.path)
                    stats["freed"] += size
                    stats["files"] += 1
                except OSError:
                    stats["skipped"] += 1
        except OSError:
            stats["skipped"] += 1


def _browser_cache_dirs() -> List[Path]:
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    roots = [local / "Microsoft/Edge/User Data", local / "Google/Chrome/User Data",
             local / "BraveSoftware/Brave-Browser/User Data"]
    subs = ["Cache/Cache_Data", "Code Cache", "GPUCache"]
    out: List[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        try:
            for prof in root.iterdir():
                if prof.is_dir() and (prof.name == "Default" or prof.name.startswith("Profile")):
                    out.extend(prof / s for s in subs if (prof / s).is_dir())
        except OSError:
            pass
    ff = local / "Mozilla/Firefox/Profiles"
    if ff.is_dir():
        try:
            out.extend(p / "cache2" for p in ff.iterdir() if (p / "cache2").is_dir())
        except OSError:
            pass
    return out


def cleanup_catalog() -> List[dict]:
    win = Path(os.environ.get("WINDIR", r"C:\Windows"))
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    pdata = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData"))
    temp = Path(os.environ.get("TEMP", str(win / "Temp")))
    return [
        {"id": "temp", "title": "Temporary files", "desc": "User and Windows temp folders.",
         "dirs": [temp, win / "Temp"], "default": True},
        {"id": "thumbs", "title": "Thumbnail & icon cache", "desc": "Explorer rebuilds it automatically.",
         "globs": [(local / "Microsoft/Windows/Explorer", ["thumbcache_*.db", "iconcache_*.db"])], "default": True},
        {"id": "wu", "title": "Windows Update download cache", "desc": "Downloaded update files that are already installed.",
         "dirs": [win / "SoftwareDistribution/Download"], "stop": ["wuauserv", "bits"], "default": True},
        {"id": "do", "title": "Delivery Optimization cache", "desc": "Peer-to-peer update cache.",
         "dirs": [win / "ServiceProfiles/NetworkService/AppData/Local/Microsoft/Windows/DeliveryOptimization/Cache"],
         "default": True},
        {"id": "wer", "title": "Error reports & crash dumps", "desc": "WER reports, minidumps, MEMORY.DMP.",
         "dirs": [pdata / "Microsoft/Windows/WER", local / "Microsoft/Windows/WER", local / "CrashDumps",
                  win / "Minidump", win / "LiveKernelReports"],
         "files": [win / "MEMORY.DMP"], "default": True},
        {"id": "logs", "title": "Old Windows logs", "desc": "CBS / setup log files (in-use files are skipped).",
         "globs": [(win / "Logs/CBS", ["*.log", "*.cab"])], "default": False},
        {"id": "browsers", "title": "Browser caches", "desc": "Edge, Chrome, Brave, Firefox caches only (no cookies or passwords).",
         "dirs": _browser_cache_dirs(), "default": False},
        {"id": "recycle", "title": "Recycle Bin", "desc": "Permanently deletes everything in the Recycle Bin.",
         "special": "recycle", "default": False},
        {"id": "prefetch", "title": "Prefetch files", "desc": "Not recommended: Windows rebuilds it and the next launches get slower.",
         "dirs": [win / "Prefetch"], "advisory": True, "default": False},
    ]


def category_size(cat: dict) -> int:
    total = 0
    if cat.get("special") == "recycle":
        rc, out, _ = run_powershell(
            "(Get-ChildItem -LiteralPath ($env:SystemDrive + '\\$Recycle.Bin') -Force -Recurse "
            "-ErrorAction SilentlyContinue | Where-Object { -not $_.PSIsContainer } | "
            "Measure-Object -Property Length -Sum).Sum", timeout=60)
        try:
            return int(float(out.strip().splitlines()[-1]))
        except (ValueError, IndexError):
            return 0
    for d in cat.get("dirs", []):
        if Path(d).is_dir():
            total += dir_size(Path(d))
    for d, globs in cat.get("globs", []):
        if Path(d).is_dir():
            try:
                for f in Path(d).iterdir():
                    if f.is_file() and any(fnmatch.fnmatch(f.name.lower(), g.lower()) for g in globs):
                        total += f.stat().st_size
            except OSError:
                pass
    for f in cat.get("files", []):
        try:
            if Path(f).is_file():
                total += Path(f).stat().st_size
        except OSError:
            pass
    return total


def scan_cleanup() -> List[dict]:
    res = []
    for cat in cleanup_catalog():
        c = dict(cat)
        c["size"] = category_size(cat)
        res.append(c)
    return res


# ----------------------------------------------------------------------
# Drives
# ----------------------------------------------------------------------
DRIVES_PS = r"""
$out=@()
Get-Volume | Where-Object { $_.DriveType -eq 'Fixed' -and $_.DriveLetter } | ForEach-Object {
  $l=$_.DriveLetter; $m='Unspecified'
  try { $m = (Get-Partition -DriveLetter $l | Get-Disk | Get-PhysicalDisk).MediaType } catch {}
  $out += [pscustomobject]@{ letter="$l"; label="$($_.FileSystemLabel)"; size_gb=[math]::Round($_.Size/1GB,1); free_gb=[math]::Round($_.SizeRemaining/1GB,1); media="$m"; health="$($_.HealthStatus)" }
}
ConvertTo-Json -InputObject @($out) -Compress
"""


def scan_drives() -> List[dict]:
    return [d for d in as_list(ps_json(DRIVES_PS, timeout=90)) if isinstance(d, dict)]


def trim_enabled() -> Optional[bool]:
    rc, out, _ = run_cmd(["fsutil", "behavior", "query", "DisableDeleteNotify"], timeout=15)
    m = re.search(r"NTFS\s+DisableDeleteNotify\s*=\s*(\d)", out, re.I) or re.search(r"=\s*(\d)", out)
    if not m:
        return None
    return m.group(1) == "0"


def restart_explorer():
    run_cmd(["taskkill", "/f", "/im", "explorer.exe"], timeout=15)
    time.sleep(1.5)
    ok, _ = ps_try("if (-not (Get-Process explorer -ErrorAction SilentlyContinue)) { Start-Process explorer.exe }", 20)
    return ok


# ======================================================================
# Execution context + tweak library
# ======================================================================
class Ctx:
    """Passed to every tweak: logging + journaled registry writes."""

    def __init__(self, log: Callable[[str], None], journal: Journal):
        self.log = log
        self.j = journal
        self.restart: set = set()

    def reg(self, hive, path, name, data, kind=REG_DWORD) -> bool:
        try:
            self.j.set_value(hive, path, name, data, kind)
            return True
        except PermissionError:
            self.log(f"[WARN] Protected by Windows, skipped: {hive}\\{path}\\{name}")
        except OSError as e:
            self.log(f"[WARN] Registry write failed ({name}): {e}")
        return False

    def key(self, hive, path):
        self.j.ensure_key(hive, path)

    def mark(self, what: str):
        lst = self.j.state.setdefault("changed", [])
        if what not in lst:
            lst.append(what)
        self.j.save()


@dataclass
class Tweak:
    id: str
    group: str
    title: str
    desc: str
    fn: Callable
    risk: str = "safe"        # safe | caution | advanced
    restart: str = ""         # "" | explorer | signout | reboot
    rec: bool = False         # included in "Select recommended"
    win11: bool = False       # Windows 11 only


ADV = r"Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced"
CDM = r"Software\Microsoft\Windows\CurrentVersion\ContentDeliveryManager"


def tw_visual(c: Ctx):
    d = r"Control Panel\Desktop"
    r = [c.reg("HKCU", d, "MenuShowDelay", "0", REG_SZ),
         c.reg("HKCU", d, "MinAnimate", "0", REG_SZ),
         c.reg("HKCU", d, "DragFullWindows", "1", REG_SZ),
         c.reg("HKCU", d, "FontSmoothing", "2", REG_SZ),
         c.reg("HKCU", d, "FontSmoothingType", 2),
         c.reg("HKCU", ADV, "TaskbarAnimations", 0),
         c.reg("HKCU", r"Software\Microsoft\Windows\CurrentVersion\Explorer\VisualEffects", "VisualFXSetting", 3),
         c.reg("HKCU", r"Software\Microsoft\Windows\DWM", "EnableAeroPeek", 0)]
    return any(r)


def tw_transparency(c: Ctx):
    return c.reg("HKCU", r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize", "EnableTransparency", 0)


def tw_startup_delay(c: Ctx):
    return c.reg("HKCU", r"Software\Microsoft\Windows\CurrentVersion\Explorer\Serialize", "StartupDelayInMSec", 0)


def tw_kill_timeouts(c: Ctx):
    d = r"Control Panel\Desktop"
    return any([c.reg("HKCU", d, "WaitToKillAppTimeout", "2000", REG_SZ),
                c.reg("HKCU", d, "HungAppTimeout", "2000", REG_SZ)])


def tw_game_mode(c: Ctx):
    return any([c.reg("HKCU", r"Software\Microsoft\GameBar", "AutoGameModeEnabled", 1),
                c.reg("HKCU", r"Software\Microsoft\GameBar", "AllowAutoGameMode", 1)])


def tw_game_dvr(c: Ctx):
    return any([c.reg("HKCU", r"System\GameConfigStore", "GameDVR_Enabled", 0),
                c.reg("HKCU", r"Software\Microsoft\Windows\CurrentVersion\GameDVR", "AppCaptureEnabled", 0),
                c.reg("HKCU", r"Software\Microsoft\GameBar", "UseNexusForGameBarEnabled", 0),
                c.reg("HKLM", r"SOFTWARE\Policies\Microsoft\Windows\GameDVR", "AllowGameDVR", 0)])


def tw_mmcss(c: Ctx):
    p = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Multimedia\SystemProfile"
    return any([c.reg("HKLM", p, "NetworkThrottlingIndex", 0xFFFFFFFF),
                c.reg("HKLM", p, "SystemResponsiveness", 10)])


ULT_SRC = "e9a42b02-d5df-448d-aa00-03f14749eb61"
ULT_DST = "7e5d2c1a-4b3f-4a90-8c6d-1f2e3a4b5c6d"
HIGH_PERF = "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"


def tw_power_plan(c: Ctx):
    rc, out, _ = run_cmd(["powercfg", "/list"], timeout=20)
    scheme = ULT_DST
    if ULT_DST not in out.lower():
        rc, _, _ = run_cmd(["powercfg", "-duplicatescheme", ULT_SRC, ULT_DST], timeout=30)
        if rc != 0:
            c.log("[INFO] Ultimate Performance is not available on this edition - using High Performance.")
            scheme = HIGH_PERF
    rc, _, _ = run_cmd(["powercfg", "-setactive", scheme], timeout=30)
    if rc == 0:
        c.mark("power")
        return True
    c.log("[WARN] Could not activate a performance power plan (Modern Standby PCs often lack one).")
    return False


def tw_hibernation(c: Ctx):
    rc, _, _ = run_cmd(["powercfg", "-h", "off"], timeout=30)
    if rc == 0:
        c.mark("hibernate")
        c.restart.add("reboot")
        return True
    return False


def tw_pagefile(c: Ctx):
    total = SystemMetrics.memory()["total_mb"]
    initial = max(1024, min(total, 16384))
    maximum = max(initial, min(int(total * 1.5), 32768))
    drive = os.environ.get("SystemDrive", "C:")
    body = ("$cs = Get-CimInstance Win32_ComputerSystem; "
            "Set-CimInstance -InputObject $cs -Property @{AutomaticManagedPagefile=$false}; "
            "Get-CimInstance Win32_PageFileSetting | Remove-CimInstance; "
            "New-CimInstance -ClassName Win32_PageFileSetting -Property @{Name='" + drive +
            "\\pagefile.sys'; InitialSize=" + str(initial) + "; MaximumSize=" + str(maximum) + "} | Out-Null")
    ok, msg = ps_try(body, timeout=120)
    if ok:
        c.mark("pagefile")
        c.log(f"[INFO] Pagefile set to {initial}-{maximum} MB.")
    else:
        c.log(f"[WARN] Pagefile change failed: {msg}")
    return ok


def tw_network(c: Ctx):
    run_cmd(["ipconfig", "/flushdns"], timeout=30)
    ok, msg = ps_try("Set-NetTCPSetting -SettingName Internet -AutoTuningLevelLocal Normal", timeout=60)
    if ok:
        c.mark("autotune")
    return True


def tw_delivery_p2p(c: Ctx):
    return c.reg("HKLM", r"SOFTWARE\Policies\Microsoft\Windows\DeliveryOptimization", "DODownloadMode", 0)


TELEMETRY_TASKS = [
    (r"\Microsoft\Windows\Application Experience\\", "Microsoft Compatibility Appraiser"),
    (r"\Microsoft\Windows\Application Experience\\", "ProgramDataUpdater"),
    (r"\Microsoft\Windows\Customer Experience Improvement Program\\", "Consolidator"),
    (r"\Microsoft\Windows\Customer Experience Improvement Program\\", "UsbCeip"),
    (r"\Microsoft\Windows\Customer Experience Improvement Program\\", "KernelCeipTask"),
    (r"\Microsoft\Windows\Feedback\Siuf\\", "DmClient"),
    (r"\Microsoft\Windows\Feedback\Siuf\\", "DmClientOnScenarioDownload"),
    (r"\Microsoft\Windows\Windows Error Reporting\\", "QueueReporting"),
    (r"\Microsoft\Windows\DiskDiagnostic\\", "Microsoft-Windows-DiskDiagnosticDataCollector"),
]


def _task_list_ps() -> str:
    items = ",".join(f"@('{ps_q(p.rstrip(chr(92)) + chr(92))}','{ps_q(n)}')" for p, n in TELEMETRY_TASKS)
    return "@(" + items + ")"


def scan_telemetry_tasks() -> List[dict]:
    script = ("$r=@(); foreach($t in " + _task_list_ps() + ") { "
              "$x = Get-ScheduledTask -TaskPath $t[0] -TaskName $t[1] -ErrorAction SilentlyContinue; "
              "if($x){ $r += [pscustomobject]@{p=$t[0]; n=$t[1]; s=\"$($x.State)\"} } }; "
              "ConvertTo-Json -InputObject @($r) -Compress")
    return [d for d in as_list(ps_json(script, 60)) if isinstance(d, dict)]


def tw_privacy(c: Ctx):
    dc = r"SOFTWARE\Policies\Microsoft\Windows\DataCollection"
    ok = [c.reg("HKLM", dc, "AllowTelemetry", 0),
          c.reg("HKLM", dc, "DoNotShowFeedbackNotifications", 1),
          c.reg("HKCU", r"Software\Microsoft\Siuf\Rules", "NumberOfSIUFInPeriod", 0),
          c.reg("HKCU", r"Software\Microsoft\Windows\CurrentVersion\Privacy",
                "TailoredExperiencesWithDiagnosticDataEnabled", 0)]
    tasks = c.j.state.setdefault("tasks", {})
    n = 0
    for t in scan_telemetry_tasks():
        if t.get("s") == "Disabled":
            continue
        okt, _ = ps_try(f"Disable-ScheduledTask -TaskPath '{ps_q(t['p'])}' -TaskName '{ps_q(t['n'])}' | Out-Null", 30)
        if okt:
            tasks[t["p"] + "|" + t["n"]] = t["s"]
            n += 1
    c.j.save()
    if n:
        c.log(f"[INFO] Disabled {n} telemetry scheduled tasks.")
    return any(ok) or n > 0


def tw_ads(c: Ctx):
    ok = [c.reg("HKCU", r"Software\Microsoft\Windows\CurrentVersion\AdvertisingInfo", "Enabled", 0)]
    for v in ("SubscribedContent-338388Enabled", "SubscribedContent-338389Enabled", "SubscribedContent-353694Enabled",
              "SubscribedContent-353696Enabled", "SubscribedContent-310093Enabled", "SubscribedContent-338393Enabled",
              "SystemPaneSuggestionsEnabled", "SoftLandingEnabled", "OemPreInstalledAppsEnabled",
              "PreInstalledAppsEnabled", "SilentInstalledAppsEnabled", "RotatingLockScreenOverlayEnabled",
              "ContentDeliveryAllowed"):
        ok.append(c.reg("HKCU", CDM, v, 0))
    ok += [c.reg("HKCU", ADV, "Start_IrisRecommendations", 0),
           c.reg("HKCU", ADV, "Start_AccountNotifications", 0),
           c.reg("HKCU", ADV, "ShowSyncProviderNotifications", 0)]
    return any(ok)


def tw_web_search(c: Ctx):
    return any([c.reg("HKCU", r"Software\Policies\Microsoft\Windows\Explorer", "DisableSearchBoxSuggestions", 1),
                c.reg("HKCU", r"Software\Microsoft\Windows\CurrentVersion\Search", "BingSearchEnabled", 0)])


def tw_ai(c: Ctx):
    return any([c.reg("HKCU", r"Software\Policies\Microsoft\Windows\WindowsCopilot", "TurnOffWindowsCopilot", 1),
                c.reg("HKCU", r"Software\Policies\Microsoft\Windows\WindowsAI", "DisableAIDataAnalysis", 1),
                c.reg("HKLM", r"SOFTWARE\Policies\Microsoft\Windows\WindowsAI", "DisableAIDataAnalysis", 1),
                c.reg("HKCU", ADV, "ShowCopilotButton", 0)])


def tw_activity(c: Ctx):
    p = r"SOFTWARE\Policies\Microsoft\Windows\System"
    return any([c.reg("HKLM", p, "EnableActivityFeed", 0), c.reg("HKLM", p, "PublishUserActivities", 0),
                c.reg("HKLM", p, "UploadUserActivities", 0)])


def tw_taskbar(c: Ctx):
    ok = [c.reg("HKCU", ADV, "ShowTaskViewButton", 0), c.reg("HKCU", ADV, "TaskbarMn", 0),
          c.reg("HKCU", ADV, "TaskbarDa", 0),
          c.reg("HKCU", r"Software\Microsoft\Windows\CurrentVersion\Search", "SearchboxTaskbarMode", 1),
          c.reg("HKLM", r"SOFTWARE\Policies\Microsoft\Dsh", "AllowNewsAndInterests", 0)]
    return any(ok)


CLSID_MENU = r"Software\Classes\CLSID\{86ca1aa0-34aa-4e8b-a509-50c905bae2a2}"


def tw_context_menu(c: Ctx):
    c.key("HKCU", CLSID_MENU)
    return c.reg("HKCU", CLSID_MENU + r"\InprocServer32", "", "", REG_SZ)


G_PERF, G_GAME, G_POWER, G_NET, G_PRIV, G_SHELL = (
    "Performance", "Gaming & Multimedia", "Power & Memory", "Network", "Privacy & Telemetry", "Shell & Explorer")

LAPTOP = has_battery() if IS_WIN else False

TWEAKS: List[Tweak] = [
    Tweak("visual", G_PERF, "Reduce UI animations & menu delay",
          "Removes menu/taskbar/window animations and Aero Peek delay. Fonts stay smooth.", tw_visual,
          restart="signout", rec=True),
    Tweak("startup_delay", G_PERF, "Remove the startup-app delay",
          "Windows waits ~10 seconds after sign-in before starting your startup apps. This removes that wait.",
          tw_startup_delay, restart="signout", rec=True),
    Tweak("kill_timeouts", G_PERF, "Faster closing of hung apps",
          "Hung apps are terminated after 2 s instead of 5 s when shutting down.", tw_kill_timeouts,
          restart="signout", rec=True),
    Tweak("transparency", G_PERF, "Disable transparency effects",
          "Turns off acrylic/blur. Helps most on weak GPUs and old laptops.", tw_transparency),
    Tweak("game_mode", G_GAME, "Enable Game Mode",
          "Prioritises the running game and prevents Windows Update from interrupting it.", tw_game_mode, rec=True),
    Tweak("game_dvr", G_GAME, "Turn off background game recording (Game DVR)",
          "Stops Xbox Game Bar background capture that costs FPS. Manual capture can still be re-enabled.",
          tw_game_dvr, rec=True),
    Tweak("mmcss", G_GAME, "Disable network throttling for multimedia",
          "Stops Windows from limiting network packets while audio/video or games run.", tw_mmcss,
          restart="reboot", rec=True),
    Tweak("power_plan", G_POWER, "Activate Ultimate Performance power plan",
          ("LAPTOP DETECTED: this drains the battery faster and runs hotter. Best for desktops."
           if LAPTOP else "Removes CPU throttling micro-delays. Best for desktops, uses more power."),
          tw_power_plan, risk="caution" if LAPTOP else "safe"),
    Tweak("hibernation", G_POWER, "Disable hibernation & Fast Startup",
          "Deletes hiberfil.sys (frees several GB). Cold boots become slightly slower on HDDs.",
          tw_hibernation, risk="caution", restart="reboot"),
    Tweak("pagefile", G_POWER, "Use a fixed pagefile size",
          "Windows manages this better in nearly all cases. Only for users who know they need it.",
          tw_pagefile, risk="advanced", restart="reboot"),
    Tweak("network", G_NET, "Flush DNS & reset TCP auto-tuning to Normal",
          "Clears the DNS cache and makes sure TCP receive auto-tuning is not crippled.", tw_network, rec=True),
    Tweak("delivery_p2p", G_NET, "Stop Windows Update peer-to-peer uploads",
          "Delivery Optimization will download from Microsoft only and will not use your upload bandwidth.",
          tw_delivery_p2p, rec=True),
    Tweak("privacy", G_PRIV, "Reduce telemetry & disable telemetry tasks",
          "Sets diagnostic data to minimum and disables the Compatibility Appraiser / CEIP scheduled tasks.",
          tw_privacy, rec=True),
    Tweak("ads", G_PRIV, "Remove ads, tips & suggested apps",
          "Turns off advertising ID, Start-menu recommendations, lock-screen tips and silent app installs.",
          tw_ads, rec=True),
    Tweak("web_search", G_PRIV, "Disable web results in Start search",
          "Start search stays local (apps, files, settings) - faster and private.", tw_web_search, rec=True),
    Tweak("ai", G_PRIV, "Disable Copilot integration & Recall data analysis",
          "Applies the official policies. Remove the app itself on the Debloat page.", tw_ai, rec=True),
    Tweak("activity", G_PRIV, "Disable Activity History",
          "Stops Timeline-style activity collection and cloud sync.", tw_activity),
    Tweak("taskbar", G_SHELL, "Declutter the taskbar",
          "Hides Task View, Chat and Widgets buttons and shrinks Search to an icon.", tw_taskbar,
          restart="explorer", win11=True),
    Tweak("context_menu", G_SHELL, "Classic right-click menu",
          "Brings back the full Windows 10 context menu (no more 'Show more options').", tw_context_menu,
          restart="explorer", win11=True),
]
TWEAK_BY_ID = {t.id: t for t in TWEAKS}

DNS_PROVIDERS = {
    "cloudflare": ("Cloudflare", ["1.1.1.1", "1.0.0.1"]),
    "google": ("Google", ["8.8.8.8", "8.8.4.4"]),
    "quad9": ("Quad9 (blocks malware)", ["9.9.9.9", "149.112.112.112"]),
}


def capture_dns() -> List[dict]:
    script = (
        "$o=@(); Get-NetAdapter | Where-Object Status -eq 'Up' | ForEach-Object { "
        "$p = Get-ItemProperty ('HKLM:\\SYSTEM\\CurrentControlSet\\Services\\Tcpip\\Parameters\\Interfaces\\' + $_.InterfaceGuid) -ErrorAction SilentlyContinue; "
        "$o += [pscustomobject]@{idx=[int]$_.ifIndex; name=\"$($_.Name)\"; static=\"$($p.NameServer)\"} }; "
        "ConvertTo-Json -InputObject @($o) -Compress")
    return [d for d in as_list(ps_json(script, 60)) if isinstance(d, dict)]


def apply_dns(c: Ctx, key: str) -> bool:
    name, addrs = DNS_PROVIDERS[key]
    lst = ",".join(f"'{a}'" for a in addrs)
    ok, msg = ps_try("Get-NetAdapter | Where-Object Status -eq 'Up' | ForEach-Object { "
                     "Set-DnsClientServerAddress -InterfaceIndex $_.ifIndex -ServerAddresses (" + lst + ") }", 60)
    if ok:
        c.mark("dns")
        run_cmd(["ipconfig", "/flushdns"], timeout=20)
    else:
        c.log(f"[WARN] DNS change failed: {msg}")
    return ok


# ======================================================================
# Actions: debloat, cleanup, services, drives, health
# ======================================================================
def remove_apps(apps: List[dict], log) -> int:
    removed = 0
    for a in apps:
        log(f"[INFO] Removing {a['name']}...")
        for full in a["installed"]:
            run_powershell(f"Remove-AppxPackage -Package '{ps_q(full)}' -AllUsers -ErrorAction SilentlyContinue", 180)
        for prov in a["provisioned"]:
            run_powershell(f"Remove-AppxProvisionedPackage -Online -PackageName '{ps_q(prov)}' "
                           f"-ErrorAction SilentlyContinue | Out-Null", 180)
    remaining = {x["id"] for x in scan_installed_apps()}
    for a in apps:
        if a["id"] in remaining:
            log(f"[WARN] {a['name']}: still present (protected by Windows or in use).")
        else:
            removed += 1
            log(f"[OK] Removed {a['name']}")
    return removed


def remove_onedrive(log) -> bool:
    log("[INFO] Stopping and uninstalling OneDrive...")
    run_cmd(["taskkill", "/f", "/im", "OneDrive.exe"], timeout=15)
    win = Path(os.environ.get("WINDIR", r"C:\Windows"))
    target = next((p for p in (win / "SysWOW64/OneDriveSetup.exe", win / "System32/OneDriveSetup.exe") if p.exists()), None)
    if target is None:
        log("[WARN] OneDrive uninstaller not found.")
        return False
    run_cmd([str(target), "/uninstall"], timeout=240)
    return not onedrive_status()["present"]


def force_remove_edge(log) -> bool:
    log("[INFO] Uninstalling Microsoft Edge (WebView2 runtime is left untouched)...")
    run_powershell("Get-AppxPackage *MicrosoftEdge* | Remove-AppxPackage -ErrorAction SilentlyContinue", 60)
    for base in (os.environ.get("ProgramFiles(x86)", ""), os.environ.get("ProgramFiles", "")):
        app = Path(base) / "Microsoft/Edge/Application" if base else None
        if not app or not app.exists():
            continue
        for ver in sorted(app.iterdir(), reverse=True):
            setup = ver / "Installer" / "setup.exe"
            if ver.is_dir() and ver.name[:1].isdigit() and setup.exists():
                run_cmd([str(setup), "--uninstall", "--system-level", "--force-uninstall"], timeout=300)
                break
    gone = not edge_installed()
    log("[OK] Microsoft Edge removed." if gone else "[WARN] Edge is still installed (Windows may protect it in your region).")
    return gone


def run_cleanup(selected: List[str], log) -> int:
    cats = {c["id"]: c for c in cleanup_catalog()}
    total = 0
    for cid in selected:
        cat = cats.get(cid)
        if not cat:
            continue
        stats = {"freed": 0, "files": 0, "skipped": 0}
        stopped = []
        for svc in cat.get("stop", []):
            if service_running(svc):
                stopped.append(svc)
                run_cmd(["net", "stop", svc], timeout=60)
        if cat.get("special") == "recycle":
            stats["freed"] = category_size(cat)
            run_powershell("Clear-RecycleBin -Force -ErrorAction SilentlyContinue", 120)
        else:
            for d in cat.get("dirs", []):
                if Path(d).is_dir():
                    purge_dir(str(d), stats)
            for d, globs in cat.get("globs", []):
                if Path(d).is_dir():
                    purge_dir(str(d), stats, globs)
            for f in cat.get("files", []):
                try:
                    if Path(f).is_file():
                        size = Path(f).stat().st_size
                        os.unlink(f)
                        stats["freed"] += size
                except OSError:
                    stats["skipped"] += 1
        for svc in stopped:
            run_cmd(["net", "start", svc], timeout=60)
        total += stats["freed"]
        extra = f" ({stats['skipped']} in-use items skipped)" if stats["skipped"] else ""
        log(f"[OK] {cat['title']}: freed {fmt_bytes(stats['freed'])}{extra}")
    return total


def run_dism_cleanup(log) -> bool:
    log("[INFO] DISM component cleanup started - this can take 5-20 minutes...")
    rc, _, _ = run_cmd(["dism.exe", "/online", "/Cleanup-Image", "/StartComponentCleanup"], timeout=3000)
    log(f"[{'OK' if rc == 0 else 'WARN'}] DISM component cleanup finished (exit code {rc}).")
    return rc == 0


def disable_services(names: List[str], ctx: Ctx):
    changed = ctx.j.state.setdefault("services_changed", [])
    ok_n = 0
    for svc in names:
        if service_info(svc) is None:
            continue
        run_cmd(["sc", "stop", svc], timeout=60)
        rc, _, _ = run_cmd(["sc", "config", svc, "start=", "disabled"], timeout=60)
        if rc == 0:
            ok_n += 1
            if svc not in changed:
                changed.append(svc)
            ctx.log(f"[OK] Service disabled: {svc}")
        else:
            ctx.log(f"[WARN] Could not disable service: {svc}")
    ctx.j.save()
    return ok_n > 0


def optimize_drive(letter: str, media: str, log) -> bool:
    if not re.fullmatch(r"[A-Za-z]", letter):
        return False
    m = media.lower()
    if m == "ssd":
        ok, msg = ps_try(f"Optimize-Volume -DriveLetter {letter} -ReTrim", 600)
        what = "TRIM"
    elif m == "hdd":
        ok, msg = ps_try(f"Optimize-Volume -DriveLetter {letter} -Defrag", 7200)
        what = "defragmentation"
    else:
        rc, _, _ = run_cmd(["defrag", f"{letter}:", "/O"], timeout=7200)
        ok, msg, what = rc == 0, f"exit code {rc}", "optimization"
    log(f"[{'OK' if ok else 'WARN'}] Drive {letter}: {what} {'done' if ok else 'failed - ' + msg}")
    return ok


def run_health(kind: str, log) -> bool:
    drive = os.environ.get("SystemDrive", "C:")
    if kind == "sfc":
        log("[INFO] System File Checker running (can take 10+ minutes)...")
        rc, _, _ = run_cmd(["sfc", "/scannow"], timeout=5400)
    elif kind == "dism":
        log("[INFO] DISM RestoreHealth running (needs internet, 10+ minutes)...")
        rc, _, _ = run_cmd(["dism.exe", "/online", "/Cleanup-Image", "/RestoreHealth"], timeout=5400)
    else:
        log("[INFO] Online disk scan (chkdsk /scan) running...")
        rc, _, _ = run_cmd(["chkdsk", drive, "/scan"], timeout=5400)
    log(f"[{'OK' if rc == 0 else 'WARN'}] {kind.upper()} finished (exit code {rc}). Details: C:\\Windows\\Logs\\CBS\\CBS.log")
    return rc == 0


# ======================================================================
# Backup & restore
# ======================================================================
TARGET_REG_KEYS = [
    r"HKCU\Control Panel\Desktop",
    r"HKCU\Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced",
    r"HKCU\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
    r"HKCU\Software\Microsoft\Windows\CurrentVersion\ContentDeliveryManager",
]
GUID_RE = re.compile(r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}")
RP_KEY = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\SystemRestore"


class BackupManager:
    @staticmethod
    def capture_state(j: Journal, cfg: dict, full: bool):
        st = j.state
        tweaks = set(cfg.get("tweaks", []))
        st["services"] = {}
        for s in OPTIMIZABLE_SERVICES:
            info = service_info(s)
            if info:
                st["services"][s] = {"start": info["start"], "running": service_running(s)}
        rc, out, _ = run_cmd(["powercfg", "/getactivescheme"], timeout=15)
        m = GUID_RE.search(out)
        st["power_scheme"] = m.group(0) if m else None
        h = Reg.read("HKLM", r"SYSTEM\CurrentControlSet\Control\Power", "HibernateEnabled")
        st["hibernate"] = bool(h and h[0] == 1)
        if full or "pagefile" in tweaks:
            rc, out, _ = run_powershell("(Get-CimInstance Win32_ComputerSystem).AutomaticManagedPagefile", 60)
            st["pagefile_auto"] = out.strip().lower() == "true"
        if full or "network" in tweaks:
            rc, out, _ = run_powershell("(Get-NetTCPSetting -SettingName Internet).AutoTuningLevelLocal", 60)
            val = out.strip()
            st["autotune"] = val if val in ("Disabled", "HighlyRestricted", "Restricted", "Normal", "Experimental") else None
        if full or cfg.get("dns"):
            st["dns"] = capture_dns()
        j.save()

    @staticmethod
    def create_restore_point(log, description: str) -> bool:
        drive = os.environ.get("SystemDrive", "C:") + "\\"
        log("[INFO] Creating Windows restore point (can take up to a minute)...")
        ps_try(f"Enable-ComputerRestore -Drive '{ps_q(drive)}'", 120)
        prev = Reg.read("HKLM", RP_KEY, "SystemRestorePointCreationFrequency")
        try:
            Reg.write("HKLM", RP_KEY, "SystemRestorePointCreationFrequency", 0, REG_DWORD)
        except OSError:
            pass
        ok, msg = ps_try(f"Checkpoint-Computer -Description '{ps_q(description)}' -RestorePointType MODIFY_SETTINGS", 300)
        try:
            if prev is None:
                Reg.delete_value("HKLM", RP_KEY, "SystemRestorePointCreationFrequency")
            else:
                Reg.write("HKLM", RP_KEY, "SystemRestorePointCreationFrequency", prev[0], prev[1])
        except OSError:
            pass
        log("[OK] Windows restore point created." if ok else f"[WARN] Restore point not created: {msg}")
        return ok

    @classmethod
    def create(cls, log, restore_point=True, cfg=None, full=False, description="Pre-optimization snapshot"):
        cfg = cfg or {}
        stamp = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        d = BACKUP_ROOT / f"Snapshot_{stamp}"
        d.mkdir(parents=True, exist_ok=True)
        j = Journal(d / "journal.json")
        log(f"[INFO] Creating snapshot {d.name}")
        reg_dir = d / "Registry"
        reg_dir.mkdir(exist_ok=True)
        n = 0
        for i, key in enumerate(TARGET_REG_KEYS):
            rc, _, _ = run_cmd(["reg", "export", key, str(reg_dir / f"key_{i}.reg"), "/y"], timeout=120)
            n += rc == 0
        log(f"[OK] Exported {n} registry branches (manual fallback copy).")
        cls.capture_state(j, cfg, full)
        (d / "manifest.json").write_text(json.dumps({
            "app": f"{APP_NAME} {APP_VERSION}", "created_at": stamp, "description": description,
            "windows_build": win_build()}, indent=2), encoding="utf-8")
        log("[OK] Saved service, power and network state.")
        if restore_point:
            cls.create_restore_point(log, f"WinTune {stamp}")
        return d, j

    @classmethod
    def restore(cls, d: Path, log) -> bool:
        if not d.exists():
            log(f"[FAIL] Snapshot folder not found: {d}")
            return False
        log(f"[INFO] Restoring snapshot {d.name}")
        jp = d / "journal.json"
        if jp.exists():
            j = Journal.load(jp)
            ok, bad = j.undo_registry(log)
            log(f"[OK] Registry: {ok} entries reverted" + (f", {bad} failed." if bad else "."))
            st, changed = j.state, set(j.state.get("changed", []))
            for svc in st.get("services_changed", []):
                prev = st.get("services", {}).get(svc)
                if prev and prev["start"] in ("auto", "demand", "disabled", "delayed-auto"):
                    run_cmd(["sc", "config", svc, "start=", prev["start"]], timeout=30)
                    if prev.get("running"):
                        run_cmd(["sc", "start", svc], timeout=30)
                    log(f"[OK] Service {svc} -> {prev['start']}")
            if "power" in changed and st.get("power_scheme"):
                run_cmd(["powercfg", "-setactive", st["power_scheme"]], timeout=30)
                log("[OK] Previous power plan re-activated.")
            if "hibernate" in changed and st.get("hibernate"):
                run_cmd(["powercfg", "-h", "on"], timeout=30)
                log("[OK] Hibernation re-enabled.")
            if "pagefile" in changed and st.get("pagefile_auto"):
                ok2, msg = ps_try("Get-CimInstance Win32_PageFileSetting | Remove-CimInstance; "
                                  "$cs=Get-CimInstance Win32_ComputerSystem; "
                                  "Set-CimInstance -InputObject $cs -Property @{AutomaticManagedPagefile=$true}", 120)
                log("[OK] Pagefile is system-managed again." if ok2 else f"[WARN] Pagefile restore failed: {msg}")
            if "autotune" in changed and st.get("autotune"):
                ps_try(f"Set-NetTCPSetting -SettingName Internet -AutoTuningLevelLocal {st['autotune']}", 60)
                log(f"[OK] TCP auto-tuning -> {st['autotune']}")
            if "dns" in changed:
                for a in st.get("dns", []):
                    srv = [s for s in re.split(r"[,\s]+", str(a.get("static", "")).strip()) if s]
                    if srv and all(re.fullmatch(r"[0-9a-fA-F:.]+", s) for s in srv):
                        lst = ",".join(f"'{s}'" for s in srv)
                        ps_try(f"Set-DnsClientServerAddress -InterfaceIndex {int(a['idx'])} -ServerAddresses ({lst})", 30)
                    else:
                        ps_try(f"Set-DnsClientServerAddress -InterfaceIndex {int(a['idx'])} -ResetServerAddresses", 30)
                log("[OK] DNS settings restored.")
            for key, prev_state in st.get("tasks", {}).items():
                path, name = key.split("|", 1)
                if prev_state != "Disabled":
                    ps_try(f"Enable-ScheduledTask -TaskPath '{ps_q(path)}' -TaskName '{ps_q(name)}' | Out-Null", 30)
            if st.get("tasks"):
                log("[OK] Telemetry scheduled tasks re-enabled.")
        else:  # snapshot made by an older version
            for f in (d / "Registry").glob("*.reg"):
                run_cmd(["reg", "import", str(f)], timeout=120)
                log(f"[OK] Imported {f.name}")
            sf = d / "services_state.json"
            if sf.exists():
                try:
                    for svc, stype in json.loads(sf.read_text(encoding="utf-8")).items():
                        if stype in ("auto", "demand", "disabled"):
                            run_cmd(["sc", "config", svc, "start=", stype], timeout=30)
                except (OSError, ValueError) as e:
                    log(f"[WARN] Could not restore services: {e}")
        log("[INFO] Note: removed apps, OneDrive, Edge and deleted cache files cannot be restored by a snapshot.")
        log("[OK] Restore finished. Restart Windows to apply everything.")
        return True


# ======================================================================
# Background workers
# ======================================================================
class TaskWorker(QObject):
    log = pyqtSignal(str)
    progress = pyqtSignal(int)
    done = pyqtSignal(object)

    def work(self) -> dict:  # pragma: no cover
        raise NotImplementedError

    def run(self):
        try:
            self.done.emit(self.work())
        except Exception as e:  # noqa: BLE001
            self.log.emit(f"[FAIL] {e}")
            self.done.emit({"ok": False, "error": str(e), "trace": traceback.format_exc()})


class BenchmarkWorker(TaskWorker):
    def work(self):
        self.progress.emit(10)
        self.log.emit("[INFO] Benchmark: sampling CPU, RAM, disk, processes, latency, boot time...")
        snap = SystemMetrics.capture()
        self.progress.emit(100)
        self.log.emit("[OK] Benchmark finished.")
        return {"ok": True, "snapshot": snap}


class ScanWorker(TaskWorker):
    def __init__(self, parts):
        super().__init__()
        self.parts = list(parts)

    def work(self):
        res: dict = {"ok": True}
        n = len(self.parts)
        for i, part in enumerate(self.parts):
            self.progress.emit(int(i / n * 100))
            if part == "apps":
                self.log.emit("[INFO] Scanning installed apps...")
                res["apps"] = scan_installed_apps()
                res["onedrive"] = onedrive_status()
                res["edge"] = edge_installed()
            elif part == "cleanup":
                self.log.emit("[INFO] Measuring cleanable files...")
                res["cleanup"] = scan_cleanup()
            elif part == "drives":
                self.log.emit("[INFO] Detecting drives...")
                res["drives"] = scan_drives()
                res["trim"] = trim_enabled()
            elif part == "startup":
                res["startup"] = enum_startup_entries()
            elif part == "services":
                self.log.emit("[INFO] Checking services...")
                res["services"] = scan_services()
        self.progress.emit(100)
        self.log.emit("[OK] Scan complete. Only items present on this PC are listed.")
        return res


class SnapshotWorker(TaskWorker):
    def __init__(self, restore_point: bool):
        super().__init__()
        self.rp = restore_point

    def work(self):
        self.progress.emit(10)
        d, _ = BackupManager.create(self.log.emit, self.rp, full=True, description="Manual snapshot")
        self.progress.emit(100)
        return {"ok": True, "snapshot_dir": str(d)}


class RestoreWorker(TaskWorker):
    def __init__(self, snapshot_dir: Path):
        super().__init__()
        self.dir = snapshot_dir

    def work(self):
        self.progress.emit(15)
        ok = BackupManager.restore(self.dir, self.log.emit)
        self.progress.emit(100)
        return {"ok": ok}


class OptimizationWorker(TaskWorker):
    def __init__(self, cfg: dict):
        super().__init__()
        self.cfg = cfg
        self.freed = 0

    def work(self):
        cfg = self.cfg
        self.progress.emit(1)
        self.log.emit("[INFO] Capturing baseline metrics (BEFORE)...")
        before = SystemMetrics.capture()
        self.progress.emit(6)
        snap_dir, journal = BackupManager.create(self.log.emit, cfg.get("restore_point", True), cfg=cfg)
        ctx = Ctx(self.log.emit, journal)
        self.progress.emit(10)

        steps: List[tuple] = []  # (label, weight, fn)

        for t in TWEAKS:
            if t.id in cfg.get("tweaks", []):
                steps.append((t.title, 2, (lambda c, t=t: t.fn(c)), t))
        if cfg.get("dns"):
            steps.append((f"DNS provider: {DNS_PROVIDERS[cfg['dns']][0]}", 2, lambda c: apply_dns(c, cfg["dns"]), None))
        st = cfg.get("startup", {})
        if st.get("disable") or st.get("enable"):
            def startup_step(c):
                n = 0
                for e in st.get("disable", []):
                    n += set_startup_state(c, e, False)
                for e in st.get("enable", []):
                    n += set_startup_state(c, e, True)
                c.log(f"[OK] Startup items changed: {n}")
                c.restart.add("signout")
                return n > 0
            steps.append(("Startup items", 2, startup_step, None))
        if cfg.get("apps"):
            steps.append(("Remove apps", 3 * len(cfg["apps"]), lambda c: remove_apps(cfg["apps"], c.log) > 0, None))
        if cfg.get("onedrive"):
            steps.append(("Remove OneDrive", 6, lambda c: remove_onedrive(c.log), None))
        if cfg.get("edge"):
            steps.append(("Remove Microsoft Edge", 8, lambda c: force_remove_edge(c.log), None))
        if cfg.get("cleanup"):
            def clean_step(c):
                self.freed = run_cleanup(cfg["cleanup"], c.log)
                return True
            steps.append(("Disk cleanup", 8, clean_step, None))
        if cfg.get("dism_cleanup"):
            steps.append(("DISM component cleanup", 25, lambda c: run_dism_cleanup(c.log), None))
        if cfg.get("enable_trim"):
            def trim_step(c):
                rc, _, _ = run_cmd(["fsutil", "behavior", "set", "DisableDeleteNotify", "0"], 15)
                c.log("[OK] TRIM enabled." if rc == 0 else "[WARN] Could not enable TRIM.")
                return rc == 0
            steps.append(("Enable TRIM", 1, trim_step, None))
        if cfg.get("services"):
            steps.append(("Disable services", 3, lambda c: disable_services(cfg["services"], c), None))
        for dr in cfg.get("drives", []):
            steps.append((f"Optimize drive {dr['letter']}:", 10,
                          (lambda c, dr=dr: optimize_drive(dr["letter"], dr["media"], c.log)), None))
        for kind in ("sfc", "dism", "chkdsk"):
            if cfg.get("health", {}).get(kind):
                steps.append((kind.upper(), 25, (lambda c, k=kind: run_health(k, c.log)), None))

        total_w = sum(s[1] for s in steps) or 1
        done_w, applied, failed, failures = 0, 0, 0, []
        for label, weight, fn, tweak in steps:
            self.log.emit(f"[INFO] >> {label}")
            try:
                res = fn(ctx)
                if res is False:
                    failed += 1
                    failures.append(label)
                    self.log.emit(f"[WARN] {label}: nothing was changed.")
                else:
                    applied += 1
                    if tweak is not None:
                        self.log.emit(f"[OK] {label}")
                        if tweak.restart:
                            ctx.restart.add(tweak.restart)
            except Exception as e:  # noqa: BLE001
                failed += 1
                failures.append(label)
                self.log.emit(f"[FAIL] {label}: {e}")
            done_w += weight
            self.progress.emit(10 + int(done_w / total_w * 82))

        journal.save()
        self.log.emit("[INFO] Capturing final metrics (AFTER)...")
        after = SystemMetrics.capture()
        self.progress.emit(100)
        return {"ok": True, "snapshot_dir": str(snap_dir), "before": before, "after": after,
                "applied": applied, "failed": failed, "failures": failures,
                "freed": self.freed, "restart": sorted(ctx.restart)}


# ======================================================================
# GUI
# ======================================================================
C_TEXT, C_MUTED = "#ece9f7", "#8d84ad"
C_OK, C_WARN, C_BAD, C_ACCENT = "#34d399", "#fbbf24", "#f87171", "#8b5cf6"

BADGE_STYLES = {
    "safe": ("#34d399", "rgba(52,211,153,36)"),
    "caution": ("#fbbf24", "rgba(251,191,36,36)"),
    "advanced": ("#f87171", "rgba(248,113,113,36)"),
    "info": ("#c4b5fd", "rgba(139,92,246,48)"),
    "neutral": ("#8d84ad", "rgba(141,132,173,36)"),
}

STYLESHEET = """
* { font-family: "Segoe UI"; font-size: 10pt; color: #ece9f7; }
QWidget { background: transparent; }
QMainWindow, QWidget#Root { background: #07050d; }
QDialog { background: #0f0b1b; }
QToolTip { background: #1a1430; color: #ece9f7; border: 1px solid #33285a; padding: 4px; }

QFrame#Sidebar { background: #0a0814; border-right: 1px solid #1b1530; }
QLabel#AppName { font-size: 13pt; font-weight: 700; color: #ffffff; }
QLabel#AppVer { color: #8d84ad; font-size: 8.5pt; }
QPushButton#Nav {
    text-align: left; padding: 11px 18px; border: none; border-left: 3px solid transparent;
    border-radius: 0px; color: #8d84ad; font-weight: 600; background: transparent;
}
QPushButton#Nav:hover { color: #ece9f7; background: #120d22; }
QPushButton#Nav:checked {
    color: #ffffff; border-left: 3px solid #8b5cf6;
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #231446, stop:1 #0a0814);
}
QLabel#SideInfo { color: #8d84ad; font-size: 8.5pt; }

QLabel#PageTitle { font-size: 20pt; font-weight: 700; color: #ffffff; }
QLabel#PageSub { color: #8d84ad; font-size: 9.5pt; }
QLabel#Chip { background: #1a1430; border: 1px solid #33285a; border-radius: 12px; padding: 4px 12px; color: #c4b5fd; font-weight: 600; }

QFrame#Card { background: #0f0b1b; border: 1px solid #241c3d; border-radius: 16px; }
QFrame#Hero {
    border: 1px solid #3b2d6b; border-radius: 16px;
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #1d1138, stop:1 #0f0b1b);
}
QLabel#CardTitle { font-size: 12pt; font-weight: 700; color: #ffffff; }
QLabel#CardSub { color: #8d84ad; font-size: 9pt; }
QLabel#Muted { color: #8d84ad; }
QLabel#BigNum { font-size: 15pt; font-weight: 700; color: #ffffff; }
QLabel#InfoKey { color: #8d84ad; font-size: 9pt; }
QLabel#InfoVal { color: #ece9f7; font-weight: 600; }

QFrame#Row { background: #130e24; border: 1px solid #221a3b; border-radius: 12px; }
QFrame#Row:hover { border: 1px solid #3b2d6b; }
QLabel#RowTitle { font-weight: 600; font-size: 10pt; color: #ffffff; }
QLabel#RowDesc { color: #8d84ad; font-size: 9pt; }
QLabel:disabled { color: #4f4770; }
QLabel#RowTitle:disabled { color: #6b6290; }
QLabel#RowDesc:disabled { color: #4f4770; }

QPushButton {
    border: none; border-radius: 9px; padding: 9px 16px; font-weight: 600;
    background: #1a1430; color: #d9d2ff;
}
QPushButton:hover { background: #271d4a; }
QPushButton:disabled { background: #120e20; color: #5b5278; }
QPushButton#Primary {
    color: #ffffff; padding: 10px 22px;
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #8b5cf6, stop:1 #6d28d9);
}
QPushButton#Primary:hover { background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #a78bfa, stop:1 #7c3aed); }
QPushButton#Primary:disabled { background: #2a2147; color: #8d84ad; }
QPushButton#Danger { background: #3b1219; color: #fca5a5; }
QPushButton#Danger:hover { background: #55192a; }
QPushButton#Ghost { background: transparent; border: 1px solid #33285a; }
QPushButton#Ghost:hover { background: #1a1430; }
QPushButton#BannerBtn { padding: 6px 14px; background: rgba(255,255,255,24); }
QPushButton#BannerBtn:hover { background: rgba(255,255,255,48); }
QPushButton#Close { padding: 2px 8px; background: transparent; color: #8d84ad; }

QLineEdit, QComboBox {
    background: #0c0916; border: 1px solid #2d2350; border-radius: 9px; padding: 8px 12px; color: #ece9f7;
    selection-background-color: #6d28d9;
}
QLineEdit:focus, QComboBox:focus { border: 1px solid #8b5cf6; }
QComboBox::drop-down { border: none; width: 26px; }
QComboBox QAbstractItemView { background: #0f0b1b; border: 1px solid #33285a; selection-background-color: #3b1d78; outline: none; }

QTableWidget {
    background: #0c0916; border: 1px solid #241c3d; border-radius: 10px; gridline-color: transparent;
    alternate-background-color: #100c1d; selection-background-color: #1d1440; outline: none;
}
QTableWidget::item { padding: 6px; border-bottom: 1px solid #181229; }
QHeaderView::section { background: #150f27; color: #8d84ad; border: none; padding: 9px; font-weight: 600; }
QTableView::indicator { width: 16px; height: 16px; border-radius: 4px; border: 1.5px solid #4a3875; background: #09070f; }
QTableView::indicator:checked { background: #8b5cf6; border: 1.5px solid #a78bfa; }

QScrollArea, QStackedWidget { background: transparent; border: none; }
QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
QScrollBar::handle:vertical { background: #2d2350; min-height: 28px; border-radius: 4px; }
QScrollBar::handle:vertical:hover { background: #5b3fb0; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }
QScrollBar:horizontal { background: transparent; height: 10px; margin: 2px; }
QScrollBar::handle:horizontal { background: #2d2350; min-width: 28px; border-radius: 4px; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0px; }

QFrame#LogPanel { background: #0a0814; border: 1px solid #1f1838; border-radius: 14px; }
QTextEdit { background: #05030a; border: 1px solid #1f1838; border-radius: 10px; padding: 8px; font-family: "Consolas"; font-size: 9pt; color: #cfc8ee; }
QProgressBar { background: #130e24; border: none; border-radius: 3px; max-height: 6px; min-height: 6px; text-align: center; color: transparent; }
QProgressBar::chunk { border-radius: 3px; background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #7c3aed, stop:1 #d946ef); }
"""


def apply_dark_titlebar(widget):
    """Dark native title bar that matches the theme (Windows 10 20H1+/11)."""
    if not IS_WIN:
        return
    try:
        hwnd = ctypes.c_void_p(int(widget.winId()))
        dwm = ctypes.windll.dwmapi
        one = ctypes.c_int(1)
        for attr in (20, 19):
            dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(one), 4)
        col = ctypes.c_int(0x000D0507)  # COLORREF 0x00BBGGRR of #07050d
        dwm.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(col), 4)
    except Exception:
        pass


def clear_layout(layout):
    while layout.count():
        item = layout.takeAt(0)
        w = item.widget()
        if w is not None:
            w.setParent(None)
            w.deleteLater()
        elif item.layout() is not None:
            clear_layout(item.layout())


def make_card(title: Optional[str] = None, sub: Optional[str] = None):
    f = QFrame()
    f.setObjectName("Card")
    lay = QVBoxLayout(f)
    lay.setContentsMargins(18, 16, 18, 16)
    lay.setSpacing(10)
    if title:
        t = QLabel(title)
        t.setObjectName("CardTitle")
        lay.addWidget(t)
    if sub:
        s = QLabel(sub)
        s.setObjectName("CardSub")
        s.setWordWrap(True)
        lay.addWidget(s)
    return f, lay


class Badge(QLabel):
    def __init__(self, text, kind="neutral"):
        super().__init__(text)
        fg, bg = BADGE_STYLES.get(kind, BADGE_STYLES["neutral"])
        self.setStyleSheet(f"QLabel{{color:{fg};background:{bg};border-radius:8px;padding:2px 9px;"
                           f"font-size:8pt;font-weight:600;}}")
        self.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)


class Switch(QAbstractButton):
    """iOS-style toggle."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(44, 24)
        self._pos = 0.0
        self._anim = QPropertyAnimation(self, b"offset", self)
        self._anim.setDuration(150)
        self.toggled.connect(self._animate)

    def _get_offset(self):
        return self._pos

    def _set_offset(self, v):
        self._pos = v
        self.update()

    offset = pyqtProperty(float, _get_offset, _set_offset)

    def _animate(self, on):
        self._anim.stop()
        self._anim.setStartValue(self._pos)
        self._anim.setEndValue(1.0 if on else 0.0)
        self._anim.start()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        if not self.isEnabled():
            track, thumb = QColor("#1c1730"), QColor("#4f4770")
        else:
            track = QColor("#8b5cf6") if self.isChecked() else QColor("#2a2244")
            thumb = QColor("#ffffff")
        p.setPen(Qt.NoPen)
        p.setBrush(track)
        p.drawRoundedRect(QRectF(0, 0, self.width(), self.height()), 12, 12)
        p.setBrush(thumb)
        p.drawEllipse(QRectF(3 + self._pos * 20, 3, 18, 18))


class OptionRow(QFrame):
    toggled = pyqtSignal(bool)

    def __init__(self, title, desc="", badges=(), checked=False):
        super().__init__()
        self.setObjectName("Row")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 10)
        lay.setSpacing(12)
        col = QVBoxLayout()
        col.setSpacing(3)
        head = QHBoxLayout()
        head.setSpacing(8)
        self.title_lbl = QLabel(title)
        self.title_lbl.setObjectName("RowTitle")
        head.addWidget(self.title_lbl)
        for text, kind in badges:
            head.addWidget(Badge(text, kind))
        head.addStretch(1)
        col.addLayout(head)
        self.desc_lbl = None
        if desc:
            self.desc_lbl = QLabel(desc)
            self.desc_lbl.setObjectName("RowDesc")
            self.desc_lbl.setWordWrap(True)
            col.addWidget(self.desc_lbl)
        lay.addLayout(col, 1)
        self.switch = Switch()
        self.switch.setChecked(checked)
        lay.addWidget(self.switch, 0, Qt.AlignVCenter)
        self.switch.toggled.connect(self.toggled)

    def isChecked(self):
        return self.switch.isChecked()

    def setChecked(self, v):
        self.switch.setChecked(v)

    def setEnabled(self, v):
        super().setEnabled(v)
        self.switch.setEnabled(v)

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton and self.switch.isEnabled():
            self.switch.toggle()
        super().mouseReleaseEvent(e)


class RingGauge(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.value = 0.0
        self.text_main = "--"
        self.caption = ""
        self.setMinimumSize(150, 150)

    def set_value(self, pct, text, caption=""):
        self.value, self.text_main, self.caption = float(pct), text, caption
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        side = min(self.width(), self.height()) - 22
        r = QRectF((self.width() - side) / 2, (self.height() - side) / 2, side, side)
        w = 12
        p.setPen(QPen(QColor("#1d1635"), w, Qt.SolidLine, Qt.RoundCap))
        p.drawArc(r, 0, 360 * 16)
        if self.value > 0:
            hot = self.value >= 90
            g = QLinearGradient(r.topLeft(), r.bottomRight())
            g.setColorAt(0, QColor("#f87171" if hot else "#7c3aed"))
            g.setColorAt(1, QColor("#fb923c" if hot else "#d946ef"))
            p.setPen(QPen(QBrush(g), w, Qt.SolidLine, Qt.RoundCap))
            p.drawArc(r, 90 * 16, -int(360 * 16 * min(self.value, 100.0) / 100.0))
        p.setPen(QColor("#ffffff"))
        p.setFont(QFont("Segoe UI", 20, QFont.Bold))
        p.drawText(QRectF(r.x(), r.y(), r.width(), r.height() * 0.58), Qt.AlignHCenter | Qt.AlignBottom, self.text_main)
        p.setPen(QColor(C_MUTED))
        p.setFont(QFont("Segoe UI", 9))
        p.drawText(QRectF(r.x(), r.y() + r.height() * 0.6, r.width(), r.height() * 0.3),
                   Qt.AlignHCenter | Qt.AlignTop, self.caption)


class Banner(QFrame):
    """Inline notification (replaces pop-up message boxes)."""
    KINDS = {"info": ("#c4b5fd", "#1a1236"), "ok": ("#34d399", "#0e2a22"),
             "warn": ("#fbbf24", "#2b2310"), "bad": ("#f87171", "#2d1216")}

    def __init__(self):
        super().__init__()
        self.setObjectName("Banner")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(16, 10, 10, 10)
        lay.setSpacing(10)
        self.text = QLabel()
        self.text.setWordWrap(True)
        lay.addWidget(self.text, 1)
        self.actions = QHBoxLayout()
        self.actions.setSpacing(8)
        lay.addLayout(self.actions)
        close = QPushButton("\u00d7")
        close.setObjectName("Close")
        close.setCursor(Qt.PointingHandCursor)
        close.clicked.connect(self.hide)
        lay.addWidget(close)
        self.hide()

    def show_message(self, kind, text, actions=()):
        fg, bg = self.KINDS.get(kind, self.KINDS["info"])
        self.setStyleSheet(f"QFrame#Banner{{background:{bg};border:1px solid {fg};border-radius:12px;}}"
                           f"QLabel{{color:{fg};font-weight:600;}}")
        clear_layout(self.actions)
        for label, cb in actions:
            b = QPushButton(label)
            b.setObjectName("BannerBtn")
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _=False, cb=cb: cb())
            self.actions.addWidget(b)
        self.text.setText(text)
        self.show()


class ConfirmDialog(QDialog):
    def __init__(self, parent, title, message, items=(), confirm_text="Continue", danger=False):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.setMinimumWidth(460)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 22, 24, 20)
        lay.setSpacing(12)
        t = QLabel(title)
        t.setObjectName("CardTitle")
        lay.addWidget(t)
        m = QLabel(message)
        m.setWordWrap(True)
        m.setObjectName("Muted")
        lay.addWidget(m)
        if items:
            box = QFrame()
            box.setObjectName("Row")
            bl = QVBoxLayout(box)
            bl.setContentsMargins(14, 10, 14, 10)
            for it in items:
                lb = QLabel("\u2022  " + it)
                bl.addWidget(lb)
            lay.addWidget(box)
        row = QHBoxLayout()
        row.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.setObjectName("Ghost")
        ok = QPushButton(confirm_text)
        ok.setObjectName("Danger" if danger else "Primary")
        cancel.clicked.connect(self.reject)
        ok.clicked.connect(self.accept)
        row.addWidget(cancel)
        row.addWidget(ok)
        lay.addLayout(row)

    def showEvent(self, e):
        super().showEvent(e)
        apply_dark_titlebar(self)


# ----------------------------------------------------------------------
# Main window
# ----------------------------------------------------------------------
PAGES = [
    ("Dashboard", "Live system health and benchmark results"),
    ("Tweaks", "Safe, reversible performance and privacy tweaks"),
    ("Debloat", "Only apps that are really installed on this PC are listed"),
    ("Startup", "Control what launches when you sign in"),
    ("Cleanup", "Only locations that contain data are listed"),
    ("Services", "Only services that exist on this PC are listed"),
    ("Maintenance", "Drive optimization and system health checks"),
    ("Backups", "Snapshots that really roll changes back"),
]
GROUP_ORDER = [G_PERF, G_GAME, G_POWER, G_NET, G_PRIV, G_SHELL]


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"{APP_NAME} {APP_VERSION}")
        self.thread: Optional[QThread] = None
        self.worker: Optional[TaskWorker] = None
        self._after_thread: List[Callable] = []
        self.rows: Dict[str, Dict[str, OptionRow]] = {}
        self.scan: dict = {"apps": [], "startup": [], "drives": []}
        self.prev_snapshot: Optional[dict] = None
        self.cpu = CpuSampler()
        self.nav_buttons: List[QPushButton] = []
        self._build()
        scr = QApplication.primaryScreen().availableGeometry()
        self.setMinimumSize(980, 640)
        self.resize(min(1280, int(scr.width() * 0.92)), min(840, int(scr.height() * 0.92)))
        self.live = QTimer(self)
        self.live.timeout.connect(self._refresh_live)
        self.live.start(2000)
        self._refresh_live()
        self._populate_snapshots()
        QTimer.singleShot(400, lambda: self.start_scan(["startup", "services", "apps", "cleanup", "drives"]))

    # ---------------- construction ----------------
    def _build(self):
        central = QWidget()
        central.setObjectName("Root")
        self.setCentralWidget(central)
        h = QHBoxLayout(central)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(0)
        h.addWidget(self._build_sidebar())

        right = QWidget()
        v = QVBoxLayout(right)
        v.setContentsMargins(24, 18, 24, 14)
        v.setSpacing(10)
        v.addLayout(self._build_topbar())
        self.banner = Banner()
        v.addWidget(self.banner)
        self.stack = QStackedWidget()
        builders = [self._page_dashboard, self._page_tweaks, self._page_debloat, self._page_startup,
                    self._page_cleanup, self._page_services, self._page_maintenance, self._page_backups]
        for b in builders:
            self.stack.addWidget(b())
        v.addWidget(self.stack, 1)
        v.addWidget(self._build_log_panel())
        h.addWidget(right, 1)
        self.setStyleSheet(STYLESHEET)
        self._goto(0)
        self._update_count()

    def _build_sidebar(self):
        side = QFrame()
        side.setObjectName("Sidebar")
        side.setFixedWidth(224)
        v = QVBoxLayout(side)
        v.setContentsMargins(0, 22, 0, 16)
        v.setSpacing(2)
        head = QHBoxLayout()
        head.setContentsMargins(20, 0, 16, 18)
        logo = QLabel()
        logo.setFixedSize(38, 38)
        logo.setAlignment(Qt.AlignCenter)
        logo.setPixmap(QPixmap(str(resource_path("logo.png"))).scaled(
            38, 38, Qt.KeepAspectRatio, Qt.SmoothTransformation
        ))
        names = QVBoxLayout()
        names.setSpacing(0)
        n1 = QLabel(APP_NAME)
        n1.setObjectName("AppName")
        n2 = QLabel(f"Version {APP_VERSION}")
        n2.setObjectName("AppVer")
        names.addWidget(n1)
        names.addWidget(n2)
        head.addWidget(logo)
        head.addSpacing(10)
        head.addLayout(names)
        v.addLayout(head)
        grp = QButtonGroup(self)
        for i, (name, _) in enumerate(PAGES):
            b = QPushButton(name)
            b.setObjectName("Nav")
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _=False, i=i: self._goto(i))
            grp.addButton(b)
            v.addWidget(b)
            self.nav_buttons.append(b)
        v.addStretch(1)
        info = QLabel(f"{os_label()}\n" + ("\u25cf Administrator" if is_admin() else "\u25cb Not elevated"))
        info.setObjectName("SideInfo")
        info.setContentsMargins(20, 0, 10, 0)
        v.addWidget(info)
        return side

    def _build_topbar(self):
        row = QHBoxLayout()
        row.setSpacing(10)
        col = QVBoxLayout()
        col.setSpacing(0)
        self.page_title = QLabel()
        self.page_title.setObjectName("PageTitle")
        self.page_sub = QLabel()
        self.page_sub.setObjectName("PageSub")
        col.addWidget(self.page_title)
        col.addWidget(self.page_sub)
        row.addLayout(col, 1)
        self.chip = QLabel("0 changes selected")
        self.chip.setObjectName("Chip")
        row.addWidget(self.chip)
        self.btn_bench = QPushButton("Run Benchmark")
        self.btn_bench.clicked.connect(self.run_benchmark)
        row.addWidget(self.btn_bench)
        self.btn_apply = QPushButton("Apply Changes")
        self.btn_apply.setObjectName("Primary")
        self.btn_apply.setCursor(Qt.PointingHandCursor)
        self.btn_apply.clicked.connect(self.start_optimization)
        row.addWidget(self.btn_apply)
        return row

    def _build_log_panel(self):
        panel = QFrame()
        panel.setObjectName("LogPanel")
        v = QVBoxLayout(panel)
        v.setContentsMargins(14, 10, 14, 12)
        v.setSpacing(8)
        head = QHBoxLayout()
        self.status = QLabel("Idle")
        self.status.setObjectName("Muted")
        title = QLabel("Activity log")
        title.setObjectName("CardTitle")
        head.addWidget(title)
        head.addSpacing(12)
        head.addWidget(self.status, 1)
        b_clear = QPushButton("Clear")
        b_clear.setObjectName("Ghost")
        b_clear.clicked.connect(lambda: self.log_box.clear())
        self.b_toggle = QPushButton("Hide")
        self.b_toggle.setObjectName("Ghost")
        self.b_toggle.clicked.connect(self._toggle_log)
        head.addWidget(b_clear)
        head.addWidget(self.b_toggle)
        v.addLayout(head)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setTextVisible(False)
        v.addWidget(self.progress)
        self.log_box = QTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setFixedHeight(130)
        v.addWidget(self.log_box)
        return panel

    def _toggle_log(self):
        vis = not self.log_box.isVisible()
        self.log_box.setVisible(vis)
        self.b_toggle.setText("Hide" if vis else "Show")

    def _page(self):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        inner = QWidget()
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(0, 4, 12, 4)
        lay.setSpacing(14)
        scroll.setWidget(inner)
        return scroll, lay

    def _reg(self, group: str, key: str, row: OptionRow) -> OptionRow:
        self.rows.setdefault(group, {})[key] = row
        row.toggled.connect(lambda _=False: self._update_count())
        return row

    @staticmethod
    def _btn(text, cb, kind=None):
        b = QPushButton(text)
        if kind:
            b.setObjectName(kind)
        b.setCursor(Qt.PointingHandCursor)
        b.clicked.connect(lambda _=False: cb())
        return b

    # ---------------- pages ----------------
    def _page_dashboard(self):
        page, lay = self._page()
        hero = QFrame()
        hero.setObjectName("Hero")
        hl = QHBoxLayout(hero)
        hl.setContentsMargins(20, 14, 20, 14)
        self.gauges = []
        for _ in range(3):
            g = RingGauge()
            hl.addWidget(g, 1)
            self.gauges.append(g)
        lay.addWidget(hero)

        card, cl = make_card("System information")
        grid = QGridLayout()
        grid.setHorizontalSpacing(30)
        grid.setVerticalSpacing(8)
        self.info = {}
        items = [("os", "Windows"), ("cpu", "Processor"), ("ram", "Installed RAM"), ("uptime", "Uptime"),
                 ("procs", "Running processes"), ("startup", "Startup apps enabled"),
                 ("boot", "Last boot time"), ("latency", "Network latency")]
        for i, (key, label) in enumerate(items):
            k = QLabel(label)
            k.setObjectName("InfoKey")
            val = QLabel("-")
            val.setObjectName("InfoVal")
            val.setWordWrap(True)
            col = QVBoxLayout()
            col.setSpacing(0)
            col.addWidget(k)
            col.addWidget(val)
            grid.addLayout(col, i // 4, i % 4)
            self.info[key] = val
        cl.addLayout(grid)
        self.info["os"].setText(os_label())
        self.info["cpu"].setText(cpu_name() if IS_WIN else "-")
        self.info["ram"].setText(f"{SystemMetrics.memory()['total_mb'] / 1024:.1f} GB" if IS_WIN else "-")
        lay.addWidget(card)

        card, cl = make_card("Benchmark",
                             "Run it any time: the result is compared with your previous run. After an optimization "
                             "it shows Before vs After. Startup and service changes only take full effect after a restart.")
        top = QHBoxLayout()
        top.addWidget(self._btn("Run Benchmark", self.run_benchmark, "Primary"))
        top.addStretch(1)
        cl.addLayout(top)
        self.cmp_hint = QLabel("No benchmark yet. Press Run Benchmark to measure this PC.")
        self.cmp_hint.setObjectName("Muted")
        cl.addWidget(self.cmp_hint)
        self.cmp_table = QTableWidget(0, 4)
        self.cmp_table.setHorizontalHeaderLabels(["Metric", "Before", "After", "Change"])
        self.cmp_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.cmp_table.verticalHeader().setVisible(False)
        self.cmp_table.verticalHeader().setDefaultSectionSize(38)
        self.cmp_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.cmp_table.setSelectionMode(QTableWidget.NoSelection)
        self.cmp_table.setAlternatingRowColors(True)
        self.cmp_table.setShowGrid(False)
        self.cmp_table.hide()
        cl.addWidget(self.cmp_table)
        lay.addWidget(card)
        lay.addStretch(1)
        return page

    def _page_tweaks(self):
        page, lay = self._page()
        bar = QHBoxLayout()
        bar.addWidget(self._btn("Select recommended", self._select_recommended))
        bar.addWidget(self._btn("Clear all", lambda: self._set_group("tweaks", False), "Ghost"))
        bar.addStretch(1)
        lay.addLayout(bar)
        risk_text = {"safe": "Safe", "caution": "Caution", "advanced": "Advanced"}
        restart_text = {"explorer": "Restarts Explorer", "signout": "Sign-out needed", "reboot": "Restart needed"}
        for g in GROUP_ORDER:
            items = [t for t in TWEAKS if t.group == g and (is_win11() or not t.win11)]
            if not items:
                continue
            card, cl = make_card(g)
            for t in items:
                badges = [(risk_text[t.risk], t.risk)]
                if t.restart:
                    badges.append((restart_text[t.restart], "info"))
                row = self._reg("tweaks", t.id, OptionRow(t.title, t.desc, badges))
                cl.addWidget(row)
            if g == G_NET:
                dns = QFrame()
                dns.setObjectName("Row")
                dl = QHBoxLayout(dns)
                dl.setContentsMargins(14, 10, 14, 10)
                tl = QVBoxLayout()
                tl.setSpacing(2)
                a = QLabel("Switch DNS provider")
                a.setObjectName("RowTitle")
                b = QLabel("Optional. Your old DNS settings are saved and restored by the snapshot.")
                b.setObjectName("RowDesc")
                b.setWordWrap(True)
                tl.addWidget(a)
                tl.addWidget(b)
                dl.addLayout(tl, 1)
                self.dns_combo = QComboBox()
                self.dns_combo.addItem("Keep current", "")
                for k, (name, addrs) in DNS_PROVIDERS.items():
                    self.dns_combo.addItem(f"{name}  ({addrs[0]})", k)
                self.dns_combo.currentIndexChanged.connect(lambda _=0: self._update_count())
                self.dns_combo.setMinimumWidth(230)
                dl.addWidget(self.dns_combo)
                cl.addWidget(dns)
            lay.addWidget(card)
        lay.addStretch(1)
        return page

    def _page_debloat(self):
        page, lay = self._page()
        card, cl = make_card("Installed apps")
        self.apps_sum = QLabel("Scanning installed apps...")
        self.apps_sum.setObjectName("CardSub")
        cl.addWidget(self.apps_sum)
        bar = QHBoxLayout()
        bar.addWidget(self._btn("Rescan", lambda: self.start_scan(["apps"])))
        bar.addWidget(self._btn("Select safe apps", self._select_safe_apps))
        bar.addWidget(self._btn("Clear", lambda: self._set_group("apps", False), "Ghost"))
        bar.addStretch(1)
        self.app_filter = QLineEdit()
        self.app_filter.setPlaceholderText("Filter apps...")
        self.app_filter.setFixedWidth(220)
        self.app_filter.textChanged.connect(self._filter_apps)
        bar.addWidget(self.app_filter)
        cl.addLayout(bar)
        self.apps_grid = QGridLayout()
        self.apps_grid.setSpacing(8)
        self.apps_grid.setColumnStretch(0, 1)
        self.apps_grid.setColumnStretch(1, 1)
        cl.addLayout(self.apps_grid)
        lay.addWidget(card)

        card, cl = make_card("Deep removal", "Larger components. Only shown as available when they are installed.")
        self.row_onedrive = self._reg("misc", "onedrive", OptionRow(
            "Uninstall Microsoft OneDrive", "Checking...", [("Caution", "caution")]))
        self.row_edge = self._reg("misc", "edge", OptionRow(
            "Uninstall Microsoft Edge",
            "Checking... Other apps (Widgets, Teams, Office) rely on WebView2, which is NOT removed. "
            "Windows Update can reinstall Edge.", [("Advanced", "advanced")]))
        cl.addWidget(self.row_onedrive)
        cl.addWidget(self.row_edge)
        lay.addWidget(card)
        lay.addStretch(1)
        return page

    def _page_startup(self):
        page, lay = self._page()
        card, cl = make_card("Startup items",
                             "Tick 'Disabled' to stop an item from launching at sign-in. Untick an already disabled item "
                             "to enable it again. Nothing is deleted - this uses the same switch as Task Manager.")
        bar = QHBoxLayout()
        bar.addWidget(self._btn("Rescan", lambda: self.start_scan(["startup"])))
        bar.addWidget(self._btn("Select 'usually safe to disable'", self._select_safe_startup))
        bar.addStretch(1)
        cl.addLayout(bar)
        self.startup_table = QTableWidget(0, 5)
        self.startup_table.setHorizontalHeaderLabels(["Disabled", "Name", "Source", "Advice", "Command"])
        hh = self.startup_table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(4, QHeaderView.Stretch)
        self.startup_table.verticalHeader().setVisible(False)
        self.startup_table.verticalHeader().setDefaultSectionSize(36)
        self.startup_table.setSelectionMode(QTableWidget.NoSelection)
        self.startup_table.setAlternatingRowColors(True)
        self.startup_table.setShowGrid(False)
        self.startup_table.setMinimumHeight(360)
        self.startup_table.itemChanged.connect(lambda *_: self._update_count())
        cl.addWidget(self.startup_table)
        lay.addWidget(card)
        lay.addStretch(1)
        return page

    def _page_cleanup(self):
        page, lay = self._page()
        card, cl = make_card("Reclaimable space")
        self.clean_sum = QLabel("Measuring...")
        self.clean_sum.setObjectName("CardSub")
        cl.addWidget(self.clean_sum)
        bar = QHBoxLayout()
        bar.addWidget(self._btn("Rescan", lambda: self.start_scan(["cleanup"])))
        bar.addWidget(self._btn("Select all non-advisory", self._select_cleanup))
        bar.addWidget(self._btn("Clear", lambda: self._set_group("cleanup", False), "Ghost"))
        bar.addStretch(1)
        cl.addLayout(bar)
        self.clean_box = QVBoxLayout()
        self.clean_box.setSpacing(8)
        cl.addLayout(self.clean_box)
        lay.addWidget(card)
        card, cl = make_card("Component store")
        cl.addWidget(self._reg("misc", "dism_cleanup", OptionRow(
            "DISM component cleanup", "Removes superseded Windows update components. Can free several GB, "
            "takes 5-20 minutes and removes the option to uninstall old updates.", [("Slow", "caution")])))
        lay.addWidget(card)
        lay.addStretch(1)
        return page

    def _page_services(self):
        page, lay = self._page()
        card, cl = make_card("Background services",
                             "Disabling services gives small gains on modern PCs. Recommended items protect privacy; "
                             "items marked 'Not recommended' usually make Windows slower, not faster.")
        bar = QHBoxLayout()
        bar.addWidget(self._btn("Rescan", lambda: self.start_scan(["services"])))
        bar.addWidget(self._btn("Select recommended", self._select_services))
        bar.addWidget(self._btn("Clear", lambda: self._set_group("services", False), "Ghost"))
        bar.addStretch(1)
        cl.addLayout(bar)
        self.svc_box = QVBoxLayout()
        self.svc_box.setSpacing(8)
        cl.addLayout(self.svc_box)
        lay.addWidget(card)
        lay.addStretch(1)
        return page

    def _page_maintenance(self):
        page, lay = self._page()
        card, cl = make_card("Drives", "TRIM for SSDs, defragmentation for hard disks - chosen automatically per drive.")
        bar = QHBoxLayout()
        bar.addWidget(self._btn("Rescan", lambda: self.start_scan(["drives"])))
        bar.addStretch(1)
        cl.addLayout(bar)
        self.trim_lbl = QLabel("")
        self.trim_lbl.setObjectName("CardSub")
        cl.addWidget(self.trim_lbl)
        self.row_trim = self._reg("misc", "enable_trim", OptionRow(
            "Enable TRIM", "TRIM is currently OFF. SSDs slow down over time without it.", [("Recommended", "safe")]))
        self.row_trim.hide()
        cl.addWidget(self.row_trim)
        self.drive_box = QVBoxLayout()
        self.drive_box.setSpacing(8)
        cl.addLayout(self.drive_box)
        lay.addWidget(card)

        card, cl = make_card("System health checks", "Long-running. Run them if Windows crashes or behaves strangely.")
        for key, title, desc in (
                ("sfc", "System File Checker (sfc /scannow)", "Verifies and repairs protected system files."),
                ("dism", "DISM RestoreHealth", "Repairs the Windows component store. Needs an internet connection."),
                ("chkdsk", "Online disk scan (chkdsk /scan)", "Checks the system drive for file-system errors without a reboot.")):
            cl.addWidget(self._reg("health", key, OptionRow(title, desc, [("Slow", "caution")])))
        lay.addWidget(card)
        lay.addStretch(1)
        return page

    def _page_backups(self):
        page, lay = self._page()
        card, cl = make_card("Safety")
        self.row_rp = OptionRow("Create a Windows restore point before applying", 
                                "Recommended. Lets you roll the whole PC back from Windows itself.",
                                [("Recommended", "safe")], checked=True)
        cl.addWidget(self.row_rp)
        lay.addWidget(card)

        card, cl = make_card("WinTune snapshots",
                             "Every run saves exactly what it changed (registry values, services, power plan, DNS, "
                             "scheduled tasks). Restoring reverts only those changes.")
        row = QHBoxLayout()
        self.snap_combo = QComboBox()
        self.snap_combo.setMinimumWidth(280)
        self.snap_combo.currentIndexChanged.connect(self._snapshot_info)
        row.addWidget(self.snap_combo, 1)
        self.btn_restore = self._btn("Restore selected", self.restore_selected, "Primary")
        row.addWidget(self.btn_restore)
        cl.addLayout(row)
        self.snap_info = QLabel("")
        self.snap_info.setObjectName("CardSub")
        cl.addWidget(self.snap_info)
        row2 = QHBoxLayout()
        self.btn_snap = self._btn("Create snapshot now", self.create_snapshot)
        row2.addWidget(self.btn_snap)
        row2.addWidget(self._btn("Open backups folder", lambda: os.startfile(str(BACKUP_ROOT)), "Ghost"))
        row2.addStretch(1)
        cl.addLayout(row2)
        note = QLabel("Cannot be restored by a snapshot: removed apps, OneDrive, Edge, deleted cache files.")
        note.setObjectName("CardSub")
        cl.addWidget(note)
        lay.addWidget(card)

        card, cl = make_card("Windows System Restore")
        cl.addWidget(self._btn("Open System Restore (rstrui)", self._open_rstrui))
        lay.addWidget(card)
        lay.addStretch(1)
        return page

    # ---------------- navigation / helpers ----------------
    def _goto(self, i):
        self.stack.setCurrentIndex(i)
        self.nav_buttons[i].setChecked(True)
        self.page_title.setText(PAGES[i][0])
        self.page_sub.setText(PAGES[i][1])

    def _set_group(self, group, value):
        for r in self.rows.get(group, {}).values():
            if r.isEnabled():
                r.setChecked(value)

    def _select_recommended(self):
        for t in TWEAKS:
            r = self.rows["tweaks"].get(t.id)
            if r:
                r.setChecked(t.rec)

    def _select_safe_apps(self):
        for a in self.scan.get("apps", []):
            r = self.rows.get("apps", {}).get(a["id"])
            if r:
                r.setChecked(a["risk"] == "safe")

    def _filter_apps(self, text):
        t = text.strip().lower()
        for a in self.scan.get("apps", []):
            r = self.rows.get("apps", {}).get(a["id"])
            if r:
                r.setVisible(t in a["name"].lower())

    def _select_cleanup(self):
        for c in self.scan.get("cleanup", []):
            r = self.rows.get("cleanup", {}).get(c["id"])
            if r:
                r.setChecked(not c.get("advisory", False))

    def _select_services(self):
        for s in self.scan.get("services", []):
            r = self.rows.get("services", {}).get(s["name"])
            if r and r.isEnabled():
                r.setChecked(s["advice"] == "recommended")

    def _select_safe_startup(self):
        t = self.startup_table
        for i, e in enumerate(self.scan.get("startup", [])):
            if e["hint"] == "safe" and e["enabled"]:
                t.item(i, 0).setCheckState(Qt.Checked)

    def _startup_changes(self):
        dis, en = [], []
        t = self.startup_table
        for i, e in enumerate(self.scan.get("startup", [])):
            it = t.item(i, 0)
            if it is None:
                continue
            want_disabled = it.checkState() == Qt.Checked
            if want_disabled and e["enabled"]:
                dis.append(e)
            elif not want_disabled and not e["enabled"]:
                en.append(e)
        return dis, en

    def _update_count(self):
        n = 0
        for g, d in self.rows.items():
            for r in d.values():
                if r.isEnabled() and r.isChecked():
                    n += 1
        if hasattr(self, "dns_combo") and self.dns_combo.currentData():
            n += 1
        if hasattr(self, "startup_table"):
            a, b = self._startup_changes()
            n += len(a) + len(b)
        self.chip.setText(f"{n} change{'s' if n != 1 else ''} selected")
        self.btn_apply.setText(f"Apply Changes ({n})" if n else "Apply Changes")
        return n

    def collect_config(self) -> dict:
        def checked(group):
            return [k for k, r in self.rows.get(group, {}).items() if r.isEnabled() and r.isChecked()]
        misc = set(checked("misc"))
        dis, en = self._startup_changes()
        sel_apps = set(checked("apps"))
        drives = [{"letter": d["letter"], "media": d["media"]} for d in self.scan.get("drives", [])
                  if d["letter"] in checked("drives")]
        return {
            "restore_point": self.row_rp.isChecked(),
            "tweaks": checked("tweaks"),
            "dns": self.dns_combo.currentData() or "",
            "startup": {"disable": dis, "enable": en},
            "apps": [a for a in self.scan.get("apps", []) if a["id"] in sel_apps],
            "onedrive": "onedrive" in misc, "edge": "edge" in misc,
            "cleanup": checked("cleanup"), "dism_cleanup": "dism_cleanup" in misc,
            "enable_trim": "enable_trim" in misc,
            "services": checked("services"), "drives": drives,
            "health": {k: True for k in checked("health")},
        }

    # ---------------- logging / thread plumbing ----------------
    def append_log(self, text: str):
        colors = {"[OK]": C_OK, "[WARN]": C_WARN, "[FAIL]": C_BAD, "[INFO]": "#b9a8f5"}
        color = next((c for p, c in colors.items() if text.startswith(p)), "#cfc8ee")
        ts = time.strftime("%H:%M:%S")
        esc = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        self.log_box.append(f'<span style="color:#5f567f">{ts}</span>  <span style="color:{color}">{esc}</span>')
        sb = self.log_box.verticalScrollBar()
        sb.setValue(sb.maximum())
        try:
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(f"{_dt.datetime.now():%Y-%m-%d %H:%M:%S} {text}\n")
        except OSError:
            pass

    def _set_busy(self, busy: bool, label=""):
        for b in (self.btn_apply, self.btn_bench, self.btn_restore, self.btn_snap):
            b.setEnabled(not busy)
        self.status.setText(f"Working: {label}" if busy else "Idle")
        if not busy:
            self.progress.setValue(0)

    def _start(self, worker: TaskWorker, on_done, label: str) -> bool:
        if self.thread is not None:
            self.banner.show_message("warn", "Another task is still running. Please wait until it finishes.")
            return False
        self.thread = QThread(self)
        self.worker = worker
        worker.moveToThread(self.thread)
        self.thread.started.connect(worker.run)
        worker.log.connect(self.append_log)
        worker.progress.connect(self.progress.setValue)
        worker.done.connect(on_done)
        worker.done.connect(self.thread.quit)
        self.thread.finished.connect(self._cleanup_thread)
        self._set_busy(True, label)
        self.thread.start()
        return True

    def _cleanup_thread(self):
        if self.thread is not None:
            self.thread.deleteLater()
        self.thread = None
        self.worker = None
        self._set_busy(False)
        pending, self._after_thread = self._after_thread, []
        for cb in pending:
            cb()

    # ---------------- actions ----------------
    def start_scan(self, parts):
        if self.thread is not None:
            self._after_thread.append(lambda: self.start_scan(parts))
            return
        self._start(ScanWorker(parts), self._on_scan_done, "scanning")

    def run_benchmark(self):
        self._goto(0)
        self._start(BenchmarkWorker(), self._on_bench_done, "benchmark")

    def start_optimization(self):
        if self.thread is not None:
            return
        if self._update_count() == 0:
            self.banner.show_message("warn", "Nothing selected yet. Pick some tweaks, apps or cleanup items first.")
            return
        cfg = self.collect_config()
        irreversible = []
        if cfg["apps"]:
            irreversible.append(f"Remove {len(cfg['apps'])} app(s): " + ", ".join(a["name"] for a in cfg["apps"][:6])
                                + ("..." if len(cfg["apps"]) > 6 else ""))
        if cfg["onedrive"]:
            irreversible.append("Uninstall OneDrive")
        if cfg["edge"]:
            irreversible.append("Uninstall Microsoft Edge")
        if cfg["cleanup"] or cfg["dism_cleanup"]:
            irreversible.append("Permanently delete selected cache / junk files")
        if irreversible:
            od = onedrive_status()
            msg = ("These actions cannot be undone by a snapshot. Your registry and service settings are still "
                   "backed up first.")
            if cfg["onedrive"] and od["folders_redirected"]:
                msg += ("\n\nWARNING: your Documents/Desktop folders are synced with OneDrive. Make sure your files "
                        "are also stored locally before removing it.")
            dlg = ConfirmDialog(self, "Confirm changes", msg, irreversible, "Apply", danger=True)
            if dlg.exec_() != QDialog.Accepted:
                return
        self._start(OptimizationWorker(cfg), self._on_opt_done, "optimizing")

    def create_snapshot(self):
        self._start(SnapshotWorker(self.row_rp.isChecked()), self._on_snapshot_done, "snapshot")

    def restore_selected(self):
        path = self.snap_combo.currentData()
        if not path:
            self.banner.show_message("warn", "No snapshot selected.")
            return
        dlg = ConfirmDialog(self, "Restore snapshot",
                            f"Revert the changes recorded in {self.snap_combo.currentText()}?",
                            ["Registry values, services, power plan, DNS and scheduled tasks are put back",
                             "Removed apps and deleted files are not restored"], "Restore")
        if dlg.exec_() == QDialog.Accepted:
            self._start(RestoreWorker(Path(path)), self._on_restore_done, "restoring")

    def _open_rstrui(self):
        try:
            os.startfile("rstrui.exe")
        except OSError as e:
            self.banner.show_message("bad", f"Could not open System Restore: {e}")

    def _restart_explorer(self):
        ok = restart_explorer()
        self.banner.show_message("ok" if ok else "warn",
                                 "Explorer restarted." if ok else "Explorer could not be restarted automatically.")

    def _restart_pc(self):
        dlg = ConfirmDialog(self, "Restart Windows", "Save your work first. Windows restarts in 15 seconds.",
                            confirm_text="Restart now")
        if dlg.exec_() == QDialog.Accepted:
            run_cmd(["shutdown", "/r", "/t", "15", "/c", "WinTune Studio: applying changes"], timeout=15)
            self.banner.show_message("info", "Restarting in 15 seconds...",
                                     [("Cancel restart", self._cancel_restart)])

    def _cancel_restart(self):
        run_cmd(["shutdown", "/a"], timeout=15)
        self.banner.show_message("ok", "Restart cancelled.")

    # ---------------- result handlers ----------------
    def _on_scan_done(self, res):
        if not res.get("ok"):
            self.banner.show_message("bad", f"Scan failed: {res.get('error')}")
            return
        if "startup" in res:
            self._fill_startup(res["startup"])
        if "services" in res:
            self._fill_services(res["services"])
        if "apps" in res:
            self._fill_apps(res["apps"], res.get("onedrive", {}), res.get("edge", False))
        if "cleanup" in res:
            self._fill_cleanup(res["cleanup"])
        if "drives" in res:
            self._fill_drives(res["drives"], res.get("trim"))
        self._update_count()

    def _fill_startup(self, entries):
        self.scan["startup"] = entries
        t = self.startup_table
        t.blockSignals(True)
        t.setRowCount(len(entries))
        hint_txt = {"keep": ("System / driver - keep", C_BAD), "safe": ("Usually safe to disable", C_OK),
                    "review": ("Review", C_MUTED)}
        for i, e in enumerate(entries):
            chk = QTableWidgetItem()
            chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            chk.setCheckState(Qt.Unchecked if e["enabled"] else Qt.Checked)
            t.setItem(i, 0, chk)
            txt, col = hint_txt[e["hint"]]
            for j, val in enumerate((e["name"], e["source"], txt, e["command"]), start=1):
                it = QTableWidgetItem(val)
                it.setFlags(Qt.ItemIsEnabled)
                if j == 3:
                    it.setForeground(QColor(col))
                if j == 4:
                    it.setToolTip(val)
                t.setItem(i, j, it)
        t.blockSignals(False)
        enabled = sum(1 for e in entries if e["enabled"])
        self.nav_buttons[3].setText(f"Startup  \u00b7  {enabled}")
        self.info["startup"].setText(str(enabled))

    def _fill_services(self, svcs):
        self.scan["services"] = svcs
        self.rows["services"] = {}
        clear_layout(self.svc_box)
        advice = {"recommended": ("Recommended", "safe"), "situational": ("Situational", "caution"),
                  "avoid": ("Not recommended", "advanced")}
        for s in svcs:
            state = f"Startup: {s['start']}, {'running' if s['running'] else 'stopped'}"
            row = OptionRow(s["title"], f"{s['note']}  [{state}]", [advice[s["advice"]]])
            self._reg("services", s["name"], row)
            if s["start"] == "disabled":
                row.setEnabled(False)
            self.svc_box.addWidget(row)
        if not svcs:
            self.svc_box.addWidget(QLabel("None of the optional services exist on this PC."))
        self.nav_buttons[5].setText(f"Services  \u00b7  {len(svcs)}")

    def _fill_apps(self, apps, od, edge):
        self.scan["apps"] = apps
        self.rows["apps"] = {}
        clear_layout(self.apps_grid)
        risk = {"safe": ("Safe", "safe"), "caution": ("Check first", "caution")}
        for i, a in enumerate(apps):
            note = a.get("note", "")
            if not a["installed"] and a["provisioned"]:
                note = ("Only staged for new user accounts. " + note).strip()
            row = self._reg("apps", a["id"], OptionRow(a["name"], note, [risk[a["risk"]]]))
            self.apps_grid.addWidget(row, i // 2, i % 2)
        total_cat = len(BLOAT_CATALOG)
        if apps:
            self.apps_sum.setText(f"{len(apps)} of {total_cat} known bloatware apps are installed on this PC. "
                                  f"The other {total_cat - len(apps)} are not present and are hidden.")
        else:
            self.apps_sum.setText("No known bloatware found - this installation is already clean.")
        self.nav_buttons[2].setText(f"Debloat  \u00b7  {len(apps)}")
        # OneDrive
        r = self.row_onedrive
        r.setEnabled(bool(od.get("present")))
        if od.get("present"):
            txt = "Removes the OneDrive client and its startup entry."
            if od.get("folders_redirected"):
                txt += "  WARNING: Documents/Desktop are redirected to OneDrive - back them up first."
        else:
            txt = "Not installed on this PC."
            r.setChecked(False)
        r.desc_lbl.setText(txt)
        # Edge
        e = self.row_edge
        e.setEnabled(bool(edge))
        if not edge:
            e.setChecked(False)
            e.desc_lbl.setText("Not installed on this PC.")
        self._filter_apps(self.app_filter.text())

    def _fill_cleanup(self, cats):
        self.scan["cleanup"] = cats
        self.rows["cleanup"] = {}
        clear_layout(self.clean_box)
        shown = [c for c in cats if c["size"] > 0]
        for c in shown:
            badges = [(fmt_bytes(c["size"]), "info")]
            if c.get("advisory"):
                badges.append(("Not recommended", "advanced"))
            row = self._reg("cleanup", c["id"], OptionRow(c["title"], c["desc"], badges,
                                                          checked=bool(c.get("default"))))
            self.clean_box.addWidget(row)
        total = sum(c["size"] for c in shown if not c.get("advisory"))
        hidden = len(cats) - len(shown)
        if shown:
            self.clean_sum.setText(f"About {fmt_bytes(total)} can be reclaimed safely."
                                   + (f" {hidden} location(s) are already clean and hidden." if hidden else ""))
        else:
            self.clean_sum.setText("Nothing to clean - all locations are empty.")
        self.nav_buttons[4].setText(f"Cleanup  \u00b7  {fmt_bytes(total)}")

    def _fill_drives(self, drives, trim):
        self.scan["drives"] = drives
        self.rows["drives"] = {}
        clear_layout(self.drive_box)
        what = {"ssd": "Will run TRIM", "hdd": "Will defragment"}
        for d in drives:
            media = d.get("media", "Unspecified")
            title = f"{d['letter']}:  {d.get('label') or 'Local Disk'}"
            desc = (f"{d['size_gb']} GB total, {d['free_gb']} GB free, health: {d.get('health', '?')}.  "
                    f"{what.get(media.lower(), 'Will let Windows pick the right optimization')}.")
            row = self._reg("drives", d["letter"], OptionRow(title, desc, [(media, "info")]))
            self.drive_box.addWidget(row)
        if not drives:
            self.drive_box.addWidget(QLabel("No fixed drives detected."))
        if trim is None:
            self.trim_lbl.setText("TRIM status could not be determined.")
            self.row_trim.setChecked(False)
            self.row_trim.hide()
        elif trim:
            self.trim_lbl.setText("TRIM is enabled.")
            self.row_trim.hide()
            self.row_trim.setChecked(False)
        else:
            self.trim_lbl.setText("TRIM is disabled on this PC.")
            self.row_trim.show()

    def _fill_compare(self, rows):
        t = self.cmp_table
        t.setRowCount(len(rows))
        colors = {"good": C_OK, "bad": C_BAD, "neutral": C_MUTED}
        for i, (label, b, a, chg, verdict) in enumerate(rows):
            for j, val in enumerate((label, b, a, chg)):
                it = QTableWidgetItem(val)
                it.setTextAlignment(Qt.AlignVCenter | (Qt.AlignLeft if j == 0 else Qt.AlignCenter))
                if j == 3:
                    it.setForeground(QColor(colors[verdict]))
                t.setItem(i, j, it)
        t.setFixedHeight(40 + 38 * len(rows))
        t.show()
        self.cmp_hint.hide()

    def _update_info_from_snapshot(self, s):
        if s.get("boot_s") is not None:
            self.info["boot"].setText(f"{s['boot_s']:.1f} s")
        self.info["startup"].setText(str(s["startup_count"]))
        self.info["latency"].setText(f"{s['latency_ms']:.0f} ms" if s.get("latency_ms") else "offline")

    def _on_bench_done(self, res):
        if not res.get("ok"):
            self.banner.show_message("bad", f"Benchmark failed: {res.get('error')}")
            return
        snap = res["snapshot"]
        self._fill_compare(build_comparison(self.prev_snapshot, snap))
        self._update_info_from_snapshot(snap)
        first = self.prev_snapshot is None
        self.prev_snapshot = snap
        self.banner.show_message(
            "ok", "Benchmark complete. " + ("This is your baseline - run it again after changes to compare."
                                            if first else "Compared with your previous run."))

    def _on_opt_done(self, res):
        if not res.get("ok"):
            self.banner.show_message("bad", f"Optimization failed: {res.get('error')}. See the log for details.")
            return
        self._fill_compare(build_comparison(res["before"], res["after"]))
        self._update_info_from_snapshot(res["after"])
        self.prev_snapshot = res["after"]
        self._goto(0)
        msg = f"Done: {res['applied']} applied"
        if res["failed"]:
            msg += f", {res['failed']} had no effect (see log)"
        if res["freed"]:
            msg += f".  Freed {fmt_bytes(res['freed'])}"
        msg += f".  Snapshot: {Path(res['snapshot_dir']).name}."
        acts = []
        r = set(res["restart"])
        if "explorer" in r:
            acts.append(("Restart Explorer", self._restart_explorer))
        if r & {"reboot", "signout"}:
            msg += "  Restart Windows to finish applying" + ("" if "reboot" in r else " (a sign-out is enough)") + "."
            acts.append(("Restart PC", self._restart_pc))
        self.banner.show_message("warn" if res["failed"] else "ok", msg, acts)
        self._populate_snapshots()
        self._after_thread.append(lambda: self.start_scan(["startup", "services", "apps", "cleanup", "drives"]))

    def _on_snapshot_done(self, res):
        self._populate_snapshots()
        if res.get("ok"):
            self.banner.show_message("ok", f"Snapshot saved: {Path(res['snapshot_dir']).name}")
        else:
            self.banner.show_message("bad", f"Snapshot failed: {res.get('error')}")

    def _on_restore_done(self, res):
        if res.get("ok"):
            self.banner.show_message("ok", "Snapshot restored. Restart Windows to apply everything.",
                                     [("Restart PC", self._restart_pc)])
        else:
            self.banner.show_message("bad", f"Restore failed: {res.get('error', 'see log')}")
        self._after_thread.append(lambda: self.start_scan(["startup", "services"]))

    # ---------------- snapshots / live ----------------
    def _populate_snapshots(self):
        self.snap_combo.blockSignals(True)
        self.snap_combo.clear()
        try:
            dirs = sorted([p for p in BACKUP_ROOT.iterdir() if p.is_dir()], key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            dirs = []
        for d in dirs:
            self.snap_combo.addItem(d.name, str(d))
        self.snap_combo.blockSignals(False)
        self._snapshot_info()

    def _snapshot_info(self, *_):
        path = self.snap_combo.currentData()
        if not path:
            self.snap_info.setText("No snapshots yet. One is created automatically before every run.")
            return
        jp = Path(path) / "journal.json"
        try:
            if jp.exists():
                data = json.loads(jp.read_text(encoding="utf-8"))
                st = data.get("state", {})
                self.snap_info.setText(f"{len(data.get('entries', []))} registry changes recorded, "
                                       f"{len(st.get('services_changed', []))} services changed, "
                                       f"{len(st.get('tasks', {}))} scheduled tasks disabled.")
            else:
                self.snap_info.setText("Snapshot from an older version (registry export + services only).")
        except (OSError, ValueError):
            self.snap_info.setText("Snapshot details unavailable.")

    def _refresh_live(self):
        if not IS_WIN:
            return
        cpu = self.cpu.sample()
        mem = SystemMetrics.memory()
        dk = SystemMetrics.disk()
        self.gauges[0].set_value(cpu, f"{cpu:.0f}%", "CPU load")
        self.gauges[1].set_value(mem["usage_pct"], f"{mem['usage_pct']:.0f}%",
                                 f"RAM  {mem['used_mb'] / 1024:.1f} / {mem['total_mb'] / 1024:.1f} GB")
        self.gauges[2].set_value(dk["used_pct"], f"{dk['used_pct']:.0f}%", f"Disk  {dk['free_gb']:.0f} GB free")
        self.info["uptime"].setText(SystemMetrics.uptime_text())
        self.info["procs"].setText(str(SystemMetrics.process_count()))

    # ---------------- window events ----------------
    def showEvent(self, e):
        super().showEvent(e)
        apply_dark_titlebar(self)

    def closeEvent(self, e):
        if self.thread is not None:
            dlg = ConfirmDialog(self, "Task still running",
                                "Closing now may leave a change half-applied. Quit anyway?",
                                confirm_text="Quit anyway", danger=True)
            if dlg.exec_() != QDialog.Accepted:
                e.ignore()
                return
            os._exit(0)
        e.accept()


# ======================================================================
# Launcher: elevated, GUI-only (no console window)
# ======================================================================
def _spawn(exe: str, args: List[str], elevated: bool) -> bool:
    if elevated:
        r = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, subprocess.list2cmdline(args), os.getcwd(), 1)
        return r > 32
    subprocess.Popen([exe] + args, creationflags=0x00000008 | CREATE_NO_WINDOW, close_fds=True)
    return True


def _msgbox(text: str):
    try:
        ctypes.windll.user32.MessageBoxW(None, text, APP_NAME, 0x10)
    except Exception:
        pass


def ensure_gui_launch() -> bool:
    """True if this process should show the window. Otherwise a hidden, elevated copy was started."""
    if "--no-relaunch" in sys.argv:
        return True
    frozen = getattr(sys, "frozen", False)
    pyw = Path(sys.executable).with_name("pythonw.exe")
    exe = sys.executable if (frozen or not pyw.exists()) else str(pyw)
    args = ([] if frozen else [os.path.abspath(sys.argv[0])]) + [a for a in sys.argv[1:] if a != "--relaunched"] + ["--relaunched"]
    if not is_admin():
        if not _spawn(exe, args, True):
            _msgbox("Administrator rights are required to optimize Windows.")
        return False
    has_console = bool(ctypes.windll.kernel32.GetConsoleWindow())
    if has_console and not frozen and "--relaunched" not in sys.argv and pyw.exists():
        _spawn(str(pyw), args, False)
        return False
    if has_console:
        try:
            ctypes.windll.user32.ShowWindow(ctypes.windll.kernel32.GetConsoleWindow(), 0)
        except Exception:
            pass
    return True


CRASH_LOG = BACKUP_ROOT / "crash.log"


def _report_crash(exc_type, exc, tb):
    text = "".join(traceback.format_exception(exc_type, exc, tb))
    try:
        with open(CRASH_LOG, "a", encoding="utf-8") as f:
            f.write(f"\n===== {_dt.datetime.now():%Y-%m-%d %H:%M:%S} =====\n{text}")
    except OSError:
        pass
    _msgbox(f"{APP_NAME} crashed.\n\nDetails were saved to:\n{CRASH_LOG}\n\n{text[-600:]}")


def main():
    sys.excepthook = _report_crash
    try:
        if not is_windows():
            print(f"{APP_NAME} requires Microsoft Windows.")
            sys.exit(1)
        if not ensure_gui_launch():
            sys.exit(0)
        if hasattr(Qt, "AA_EnableHighDpiScaling"):
            QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
        if hasattr(Qt, "AA_UseHighDpiPixmaps"):
            QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
        app = QApplication(sys.argv)
        app.setApplicationName(APP_NAME)
        app.setWindowIcon(QIcon(str(resource_path("logo.png"))))
        app.setStyle("Fusion")
        app.setFont(QFont("Segoe UI", 10))
        win = MainWindow()
        win.show()
        win.raise_()
        win.activateWindow()
        sys.exit(app.exec_())
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001
        _report_crash(*sys.exc_info())
        sys.exit(1)


if __name__ == "__main__":
    main()