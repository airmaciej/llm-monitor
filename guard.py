"""Take over from an older monitor instance at startup (web AND ascii).
Author: maciej@gmx.net

Scenario: the launcher is started while an older monitor is still running —
after an update, or the ASCII view while the web one runs (or vice versa).
AMDuProfPcm allows a single client and the web port must be free, so the
new instance takes over: every process OLDER than us that runs this
monitor's app.py / ascii_app.py is killed, we wait ~1.2 s for the OS to
terminate its AMDuProfPcm child (Windows job object, KILL_ON_JOB_CLOSE)
and free the port, then continue.

Processes NEWER than us are never touched — if two instances start at the
same time, the older one yields, the newest always wins. Our own ancestor
processes (the shell/launcher that started us, whose command line may
contain our script path) are never touched either. The PowerShell
launcher wrappers are not killed (they exit on their own when their Python
child dies).
"""
from __future__ import annotations

import os
import time

import psutil

_WAIT_S = 1.2   # let the job object kill uProf children + free the port


def _ancestors(pid: int) -> set[int]:
    """PIDs of all ancestors of `pid` (parents, grandparents, ...).

    The launcher shell/terminal that started us often has our script path
    ("...llm_monitorN\\app.py") in its own command line — without this
    check the takeover would kill the very process that started us.
    """
    anc: set[int] = set()
    try:
        p = psutil.Process(pid)
        while True:
            pp = p.parent()
            if pp is None:
                break
            anc.add(pp.pid)
            p = pp
    except Exception:
        pass
    return anc


def kill_older_instances() -> list[int]:
    """Kill older llm_monitor python instances. Returns their PIDs."""
    me = os.getpid()
    try:
        my_start = psutil.Process(me).create_time()
    except Exception:
        return []
    protected = _ancestors(me)   # never kill what started us
    killed = []
    for p in psutil.process_iter(["pid", "cmdline", "create_time"]):
        try:
            pid = p.pid
            if not pid or pid == me or pid in protected:
                continue
            cmd = " ".join(p.info.get("cmdline") or [])
            if not cmd:
                continue
            low = cmd.lower()
            # the script path contains the monitor folder name — either
            # llm_monitorN (Windows) or llm-monitor (a Linux clone)
            if ("app.py" in low or "ascii_app.py" in low) \
                    and ("llm_monitor" in low or "llm-monitor" in low):
                ct = p.info.get("create_time") or 0
                if ct < my_start:
                    p.kill()
                    killed.append(pid)
        except Exception:
            continue
    if killed:
        time.sleep(_WAIT_S)
    return killed