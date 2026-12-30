"""Memory readings and a small technical log, so problems on other computers can be understood.

The log (data/diagnostics.jsonl) keeps only numbers and short codes: program version, system, cores, memory, how many
worker processes ran, how much memory they needed, restarts and the outcome. Never a lesson name, link, file name,
transcript or result. It stays on this computer; a short summary is added to a problem report only when the person
sends one, and the report screen shows exactly what is added.
"""
from __future__ import annotations

import functools
import json
import os
import platform
import re
import subprocess
import sys
import threading
import time

from . import VERSION, config

FILE = config.DATA_DIR / "diagnostics.jsonl"
KEEP = 300
_lock = threading.Lock()


# ---------------------------------------------------------------- memory
def _win_status():
    import ctypes

    class MemoryStatus(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
    m = MemoryStatus()
    m.dwLength = ctypes.sizeof(MemoryStatus)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
    return m


@functools.lru_cache(maxsize=1)
def ram_total_gb() -> float:
    try:
        if os.name == "nt":
            return _win_status().ullTotalPhys / 1e9
        if sys.platform == "darwin":
            return int(subprocess.run(["/usr/sbin/sysctl", "-n", "hw.memsize"], capture_output=True, text=True,
                                      timeout=3).stdout.strip()) / 1e9
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1e9
    except Exception:
        return 8.0


def ram_free_gb() -> float | None:
    """Memory that programs can still get without the system having to swap. None if it can't be read."""
    try:
        if os.name == "nt":
            return _win_status().ullAvailPhys / 1e9
        if sys.platform == "darwin":
            out = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, text=True, timeout=3).stdout
            page = int(re.search(r"page size of (\d+) bytes", out).group(1))
            pages = {k.strip(): int(v.strip().rstrip(".")) for k, v in re.findall(r"^([^:\n]+):\s+(\d+)\.?$", out, re.M)}
            free = sum(pages.get(k, 0) for k in ("Pages free", "Pages inactive", "Pages speculative", "Pages purgeable"))
            return free * page / 1e9
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024 / 1e9
    except Exception:
        pass
    return None


def memory_critical() -> bool | None:
    """macOS: the system's own signal that memory is about to run out (None elsewhere or if unknown)."""
    if sys.platform != "darwin":
        return None
    try:
        level = int(subprocess.run(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"], capture_output=True,
                                   text=True, timeout=3).stdout.strip())
        return level >= 4
    except Exception:
        return None


def own_peak_gb() -> float | None:
    """The most memory this process has used so far."""
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            class Counters(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                            ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                            ("PeakPagefileUsage", ctypes.c_size_t)]
            c = Counters()
            c.cb = ctypes.sizeof(Counters)
            k32 = ctypes.windll.kernel32
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            k32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
            if not k32.K32GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(c), c.cb):
                return None
            return c.PeakWorkingSetSize / 1e9
        import resource
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return peak / 1e9 if sys.platform == "darwin" else peak * 1024 / 1e9
    except Exception:
        return None


def cores() -> tuple[int, int]:
    """(logical, physical guess) - hyper-threading siblings count twice in os.cpu_count()."""
    n = os.cpu_count() or 4
    return n, (max(1, n // 2) if n >= 4 else n)


def system() -> dict:
    free = ram_free_gb()
    return {"version": VERSION, "os": f"{platform.system()} {platform.release()}", "machine": platform.machine(),
            "cores": cores()[0], "ram_gb": round(ram_total_gb(), 1),
            "ram_free_gb": None if free is None else round(free, 1)}


# ---------------------------------------------------------------- the log
def record(entry: dict) -> None:
    """Add one line to the technical log (numbers and codes only)."""
    line = {"time": time.strftime("%Y-%m-%d %H:%M"), **system(), **entry}
    try:
        with _lock:
            lines = FILE.read_text(encoding="utf-8").splitlines() if FILE.exists() else []
            lines.append(json.dumps(line, ensure_ascii=False))
            tmp = FILE.with_suffix(".tmp")
            tmp.write_text("\n".join(lines[-KEEP:]) + "\n", encoding="utf-8")
            tmp.replace(FILE)
    except OSError:
        pass


def recent(n: int = 5) -> list[dict]:
    try:
        lines = FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines[-n:]:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def _fmt(v) -> str:
    return "?" if v is None else str(v)


def summary() -> str:
    """The text added to a problem report: this computer and the last analyses, numbers only."""
    s = system()
    rows = [f"System: {s['os']} ({s['machine']}), wątki procesora: {s['cores']}, RAM: {s['ram_gb']} GB, "
            f"wolne teraz: {_fmt(s['ram_free_gb'])} GB"]
    for e in recent(5):
        rows.append(f"{e.get('time')} · {e.get('outcome', '?')} · lekcja {_fmt(e.get('lesson_min'))} min · "
                    f"tryb {e.get('mode', '?')} · procesy {_fmt(e.get('workers_start'))}→{_fmt(e.get('workers_end'))} · "
                    f"wolne RAM {_fmt(e.get('ram_free_start_gb'))}→min {_fmt(e.get('ram_free_min_gb'))} GB · "
                    f"proces maks. {_fmt(e.get('worker_peak_gb'))} GB · ponowienia {_fmt(e.get('restarts'))}"
                    + (f" ({e['restart_reasons']})" if e.get("restart_reasons") else "")
                    + (f" · błąd {e['error']}" if e.get("error") else "")
                    + (f" · czas {_fmt(e.get('total_min'))} min" if e.get("total_min") is not None else ""))
    return "\n".join(rows)
