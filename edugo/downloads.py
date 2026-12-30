"""Where "Pobierz dźwięk" and "Pobierz wideo" save their files: a folder the person chooses, remembered in data/downloads.json."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from . import UserError, config

FILE = config.DATA_DIR / "downloads.json"
_picking = threading.Lock()

# Runs as its own small process, because a window can't be opened from the web server's threads.
_WINDOW = """
import sys, tkinter
from tkinter import filedialog
try:
    import ctypes
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
except Exception:
    pass
root = tkinter.Tk()
root.withdraw()
root.attributes("-topmost", True)
path = filedialog.askdirectory(parent=root, initialdir=sys.argv[1], title="eduGO Analiza", mustexist=True)
sys.stdout.buffer.write((path or "").encode("utf-8"))
"""


def folder() -> Path | None:
    """The chosen folder, or None when it was never chosen or no longer exists."""
    try:
        path = Path(json.loads(FILE.read_text(encoding="utf-8"))["folder"])
        return path if path.is_dir() else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _remember(path: Path) -> Path:
    FILE.write_text(json.dumps({"folder": str(path)}, ensure_ascii=False), encoding="utf-8")
    return path


def system_folder() -> Path:
    """The computer's own Downloads folder."""
    if os.name == "nt":                # it may have been moved to another disk or to OneDrive
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as key:
                value = winreg.QueryValueEx(key, "{374DE290-123F-4565-9164-39C4925E467B}")[0]
            path = Path(os.path.expandvars(value))
            if path.is_dir():
                return path
        except OSError:
            pass
    path = Path.home() / "Downloads"
    path.mkdir(exist_ok=True)
    return path


def use_system_folder() -> Path:
    return _remember(system_folder())


def pick() -> Path | None:
    """Show the system's folder window. None when it was closed without choosing."""
    start = str(folder() or system_folder())
    if sys.platform == "darwin":
        command = ["osascript", "-e", "on run argv", "-e", "activate", "-e",
                   "POSIX path of (choose folder default location (POSIX file (item 1 of argv)))", "-e", "end run", start]
    else:
        command = [sys.executable, "-c", _WINDOW, start]
    if not _picking.acquire(blocking=False):
        raise UserError("Okno wyboru folderu jest już otwarte.")
    try:
        done = subprocess.run(command, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    finally:
        _picking.release()
    chosen = done.stdout.decode("utf-8", "replace").strip()
    if done.returncode and b"-128" not in done.stderr:       # -128: "Cancel" on a Mac
        print("folder window:", done.stderr.decode(errors="replace")[-500:], file=sys.stderr)
        raise UserError("Nie udało się otworzyć okna wyboru folderu.")
    return _remember(Path(chosen)) if chosen and Path(chosen).is_dir() else None


def put(file: Path, name: str, target_folder: Path) -> Path:
    """Move a finished file into the folder under a free name. When this fails, nothing is left there."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", name).strip(" .")[:150] or "nagranie"
    target, n = target_folder / f"{name}{file.suffix}", 2
    while target.exists():
        target, n = target_folder / f"{name} ({n}){file.suffix}", n + 1
    try:
        shutil.move(str(file), str(target))
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return target
