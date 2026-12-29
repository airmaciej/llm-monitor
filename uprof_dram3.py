# -*- coding: utf-8 -*-
"""
DRAM throughput measurement on AMD Ryzen via AMDuProfPcm (part of AMD uProf).
Author: maciej@gmx.net

We launch `AMDuProfPcm.exe top -m memory -I 1000 -o <file>` as a child process
and tail the CSV file — giving us real Data Fabric / UMC counters:

    Total Mem RdBw (GB/s)   — total DRAM read
    Total Mem WrBw (GB/s)   — total DRAM write
    Mem Ch-A/B RdBw/WrBw    — per channel (Package-0 column)

Requirements:
  * AMD uProf installed (Windows: default C:\\Program Files\\AMD\\AMDuProf\\bin;
    Linux: AMDuProfPcm on PATH, or AMDPROF_PCM=/path/to/binary),
  * run with administrator privileges (uProf PMU driver),
  * no other uProf/PMF clients running at the same time (counter collision).

If AMDuProfPcm is unavailable, read() returns None and the caller
should fall back to an estimate.
"""

import atexit
import ctypes
import glob
import os
import shutil
import subprocess
import sys
import tempfile
import time

_CANDIDATES = [
    r"C:\Program Files\AMD\AMDuProf\bin\AMDuProfPcm.exe",
]
_CREATE_NO_WINDOW = 0x08000000
STALL_S = 20.0        # no data for this long => restart child with -r
MAX_BACKOFF = 300.0   # give up hammering a stuck driver after this long


class _KillJob:
    """Windows job object with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE.

    The OS kills every assigned process as soon as the owner process dies for
    ANY reason (console window closed, Ctrl+C, crash, Task Manager end task).
    This makes orphaned AMDuProfPcm children structurally impossible — they
    can never outlive the monitor and never lock folders behind it.
    """

    def __init__(self):
        self.h = None
        self._k32 = None
        if sys.platform != "win32":
            return
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateJobObjectW.restype = ctypes.c_void_p
            k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
            k32.SetInformationJobObject.restype = ctypes.c_bool
            k32.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                                    ctypes.c_void_p, ctypes.c_ulong]
            k32.CloseHandle.restype = ctypes.c_bool
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            k32.AssignProcessToJobObject.restype = ctypes.c_bool
            k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p,
                                                     ctypes.c_void_p]

            class _LMT(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_longlong),
                    ("PerJobUserTimeLimit", ctypes.c_longlong),
                    ("LimitFlags", ctypes.c_ulong),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", ctypes.c_ulong),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", ctypes.c_ulong),
                    ("SchedulingClass", ctypes.c_ulong),
                ]

            class _ELMT(ctypes.Structure):
                # JOBOBJECT_EXTENDED_LIMIT_INFORMATION — required by current
                # Windows builds: SetInformationJobObject class 2 rejects the
                # basic buffer with ERROR_INVALID_PARAMETER (87); class 9 with
                # this 144-byte struct works (verified on Win11 25H2).
                _fields_ = [
                    ("Basic", _LMT),
                    ("IoCounters", ctypes.c_longlong * 6),  # _IO_COUNTER_ALL
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            h = k32.CreateJobObjectW(None, None)
            if not h:
                return
            info = _ELMT()
            info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not k32.SetInformationJobObject(h, 9, ctypes.byref(info),
                                               ctypes.sizeof(info)):
                k32.CloseHandle(h)
                return
            self.h = h
            self._k32 = k32
        except Exception:
            self.h = None

    def assign(self, handle):
        if self.h and handle:
            try:
                self._k32.AssignProcessToJobObject(
                    self.h, ctypes.c_void_p(int(handle)))
            except Exception:
                pass

    def close(self):
        if self.h:
            try:
                self._k32.CloseHandle(self.h)
            except Exception:
                pass
            self.h = None


def find_pcm() -> str | None:
    p = os.environ.get("AMDPROF_PCM")
    if p and os.path.exists(p):
        return p
    for c in _CANDIDATES:
        if os.path.exists(c):
            return c
    for pat in (r"C:\Program Files\AMD\AMDuProf*\bin\AMDuProfPcm.exe",
                r"C:\Program Files (x86)\AMD\AMDuProf*\bin\AMDuProfPcm.exe"):
        hits = glob.glob(pat)
        if hits:
            return hits[0]
    if sys.platform != "win32":
        # AMD uProf for Linux: pick it up from PATH when installed; the
        # AMDPROF_PCM variable (checked above) is the explicit override.
        found = shutil.which("AMDuProfPcm")
        if found:
            return found
    return None


def _num(s: str):
    s = s.strip()
    if not s or s == "-":
        return None
    try:
        return float(s)
    except ValueError:
        return None


class DramSampler:
    """AMDuProfPcm child process + CSV tail. read() -> dict or None (GB/s)."""

    def __init__(self, interval_ms: int = 1000):
        self.interval_ms = interval_ms
        self.exe = find_pcm()
        self.proc = None
        self.path = None
        self.last = None          # last complete reading
        self._mtime = None
        self._restarts = 0        # consecutive stall restarts (backoff)
        self.job = _KillJob()     # OS kills the child if we ever die abruptly
        if self.exe:
            self._start(interval_ms)

    def set_interval(self, interval_ms: int):
        """Restart the uProf child with a new sampling window (ms).

        uProf snaps the window to a multiple of its internal sampling
        period (100 ms -> 112 ms on Zen 3); fine — each CSV row reports
        the bandwidth averaged over the actual window.
        """
        if self.exe is None or interval_ms == self.interval_ms:
            return
        self.interval_ms = interval_ms
        self._restarts = 0
        self.close()
        self.job = _KillJob()   # close() destroyed the old job object
        self._start(interval_ms)

    # ------------------------------------------------------------ lifecycle

    def _start(self, interval_ms: int):
        try:
            fd, self.path = tempfile.mkstemp(prefix="uprof_dram_", suffix=".csv")
            os.close(fd)
        except OSError:
            self.exe = None
            return
        self._mtime = None
        self._started_t = time.monotonic()
        try:
            # -r: reclaim PMU counters held by a previous / abruptly killed
            # client — without it the driver can get stuck in "General failure"
            kw = {}
            if sys.platform == "win32":
                kw["creationflags"] = _CREATE_NO_WINDOW
            self.proc = subprocess.Popen(
                [self.exe, "top", "-m", "memory", "-I", str(interval_ms),
                 "-r", "-o", self.path],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                # run from TEMP: the child must never hold its CWD in the
                # monitor's own folder (otherwise that folder cannot be
                # deleted/updated while the monitor runs)
                cwd=tempfile.gettempdir(),
                **kw,
            )
            atexit.register(self.close)
            # tie the child's lifetime to ours: if this process dies for any
            # reason, the OS terminates AMDuProfPcm automatically (no orphans)
            h = getattr(self.proc, "handle", None)
            if h is None:
                h = getattr(self.proc, "_handle", None)
            self.job.assign(h)
        except OSError:
            # most likely missing privileges / blocked driver
            self.proc = None
            self.exe = None
            try:
                os.unlink(self.path)
            except OSError:
                pass
            self.path = None

    def close(self):
        if self.proc is not None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=3)
            except Exception:
                pass
            self.proc = None
        if self.path:
            try:
                os.unlink(self.path)
            except OSError:
                pass
            self.path = None
        self.job.close()

    # ----------------------------------------------------------------- read

    def _parse_tail(self, tail: str):
        """Parse the last complete 'DF METRICS' block. Returns dict in GB/s or None."""
        chunks = tail.split("DF METRICS")
        for chunk in reversed(chunks):
            vals = {}
            for line in chunk.splitlines():
                if "|" not in line:
                    continue
                parts = [p.strip() for p in line.split("|")]
                name = parts[0]
                # columns: [name, System, Package-0, ...]
                system = _num(parts[1]) if len(parts) > 1 else None
                pkg = _num(parts[2]) if len(parts) > 2 else None
                if name.startswith("Total Mem RdBw"):
                    vals["rd"] = system
                elif name.startswith("Total Mem WrBw"):
                    vals["wr"] = system
                elif name.startswith("Mem Ch-A RdBw"):
                    vals["ch_a_rd"] = pkg
                elif name.startswith("Mem Ch-A WrBw"):
                    vals["ch_a_wr"] = pkg
                elif name.startswith("Mem Ch-B RdBw"):
                    vals["ch_b_rd"] = pkg
                elif name.startswith("Mem Ch-B WrBw"):
                    vals["ch_b_wr"] = pkg
            if vals.get("rd") is not None and vals.get("wr") is not None:
                return vals
        return None

    def read(self):
        """Last known-good DRAM reading in GB/s: {rd, wr, ch_a_rd, ...} or None."""
        if self.exe is None:
            return None
        if self.proc.poll() is not None:      # child died — restart
            self.close()
            self.__init__(self.interval_ms)
            return self.last
        now = time.monotonic()
        delay = min(STALL_S * (2 ** self._restarts), MAX_BACKOFF)
        stalled = (now - self._started_t > delay and
                   (self.last is None or now - getattr(self, "_last_ok", 0) > delay))
        if stalled:                            # driver stuck — restart with counter reclaim
            streak = self._restarts + 1
            self.close()
            self.__init__(self.interval_ms)
            self._restarts = streak            # keep backoff across re-init
            return self.last
        try:
            size = os.path.getsize(self.path)
            with open(self.path, "rb") as f:
                f.seek(max(0, size - 32768))
                tail = f.read().decode("utf-8", "replace")
            mtime = os.path.getmtime(self.path)
        except OSError:
            return self.last
        vals = self._parse_tail(tail)
        if vals is not None and (self.last is None or mtime != self._mtime):
            self.last = vals
            self._mtime = mtime
            self._last_ok = time.monotonic()
            self._restarts = 0
        return self.last