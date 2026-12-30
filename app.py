# -*- coding: utf-8 -*-
"""
llm_monitor v7.1 — web dashboard for LLM communication monitoring.
Author: maciej@gmx.net

Runs on the portable "embeddable" Python downloaded by llm_monitor.ps1
(no installation). Third-party deps live in ./lib (psutil, pynvml);
everything else is stdlib.

DRAM bandwidth comes from AMDuProfPcm (AMD uProf, decimal GB/s — the
HWiNFO convention). NVIDIA GPUs come from NVML (full metrics incl. PCIe
and power). AMD/Intel GPUs (and any other WDDM adapter) come from
standard Windows PDH counters (gpu_counters.py): load + VRAM usage;
PCIe throughput and power have no counter source and show N/A.
Without any GPU the page still works and shows N/A.

Usage:
    python app.py [--port 8765] [--host 0.0.0.0] [--no-browser]
                  [--peak 51.2] [--disk-max 7000]
"""

import argparse
import json
import os
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
# Windows: bundled lib/ goes first (the embeddable Python has no pip).
# Linux: the bootstrap venv provides psutil; lib/ is appended LAST so it
# never shadows it (the bundled psutil binary is Windows-only) — rich and
# pynvml (pure Python) still resolve from lib/.
_WIN = sys.platform == "win32"
for p in (HERE, os.path.join(HERE, "lib")):
    if p not in sys.path:
        if _WIN:
            sys.path.insert(0, p)
        else:
            sys.path.append(p)

try:
    import psutil  # noqa: E402  (path set above)
except ImportError:
    sys.exit("psutil is required — start via ./llm_monitor.sh "
             "(or: pip install psutil)")

try:
    import pynvml
except ImportError:
    pynvml = None

try:
    from uprof_dram3 import DramSampler
except Exception:
    DramSampler = None

try:
    import gpu_counters
except Exception:
    gpu_counters = None

import hwinfo_shm
from guard import kill_older_instances

GEN_GTPS = {1: 2.5, 2: 5.0, 3: 8.0, 4: 16.0, 5: 32.0, 6: 64.0}


def disk_friendly_names() -> dict:
    names = {}
    try:
        ps = ("Get-CimInstance Win32_DiskDrive | ForEach-Object { "
              '"{0}`t{1}`t{2}" -f $_.Index, $_.Model, $_.InterfaceType }')
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", ps], text=True, timeout=20)
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3 and parts[0].strip().isdigit():
                n, model, iface = (p.strip() for p in parts[:3])
                names[f"PhysicalDrive{n}"] = f"{(model or f'Disk {n}')[:26]} ({iface})"
    except Exception:
        pass
    return names


def pcie_capacity_bps(handle) -> float:
    """PCIe link capacity in B/s (one direction): GT/s x width x encoding / 8."""
    try:
        width = pynvml.nvmlDeviceGetCurrPcieLinkWidth(handle)
        gen = pynvml.nvmlDeviceGetMaxPcieLinkGeneration(handle)
    except Exception:
        return 31.5e9  # fallback: Gen4 x16
    gts = GEN_GTPS.get(gen, 16.0)
    enc = 0.8 if gen <= 2 else 128.0 / 130.0
    return width * gts * enc / 8.0 * 1e9


class Sampler:
    VERSION = "v7.4.1"

    def __init__(self, peak_bps: float, disk_max_bps: float,
                 cpu_ppt: float = 142.0, cpu_idle: float = 25.0):
        self.peak = peak_bps
        self.disk_max = disk_max_bps
        # CPU package power model (no real counter on AM4 desktop without
        # the AMD HSMP driver — that is an EPYC/server feature)
        self.cpu_ppt = cpu_ppt
        self.cpu_idle = cpu_idle

        self.dram = None
        if DramSampler is not None:
            try:
                d = DramSampler()
                self.dram = d if d.exe else None
            except Exception:
                self.dram = None

        # real CPU package power from HWiNFO Shared Memory when available
        # (any vendor); None => the estimate below is used, marked (est.)
        try:
            self.hw = hwinfo_shm.HwInfoShm()
        except Exception:
            self.hw = None

        # --- GPUs (0..N) ---
        self.devices = []
        if pynvml is not None:
            try:
                pynvml.nvmlInit()
                for i in range(pynvml.nvmlDeviceGetCount()):
                    h = pynvml.nvmlDeviceGetHandleByIndex(i)
                    name = pynvml.nvmlDeviceGetName(h)
                    self.devices.append({
                        "idx": i,
                        "name": name.decode() if isinstance(name, bytes) else str(name),
                        "handle": h,
                        "cap": pcie_capacity_bps(h),
                    })
            except Exception:
                self.devices = []

        # --- non-NVIDIA GPUs via Windows PDH counters (AMD/Intel/...) ---
        self.cg = None
        if gpu_counters is not None:
            try:
                cg = gpu_counters.CounterGpu()
                self.cg = cg if cg.available else None
            except Exception:
                self.cg = None
        self.cg_state = {"nvml_luids": set(), "vram_totals": {},
                         "named_at": 0.0}

        self.disk_names = disk_friendly_names()
        self.disk_order = None
        self._t = time.monotonic()
        self._disk = psutil.disk_io_counters(perdisk=True)

        # background sampling: one fixed-rate thread feeds the cache, HTTP
        # handlers only read the latest snapshot (no concurrent samples ->
        # cpu_percent deltas are always one clean interval, never 0).
        # The period is runtime-switchable via /api/refresh (set_interval).
        self._lock = threading.Lock()
        self._latest = None
        self._stop = threading.Event()
        self._interval = 1.0   # sampling period, seconds (100 ms .. 5 s)

    def start(self):
        def loop():
            hint_shown = False
            while not self._stop.is_set():
                try:
                    snap = self.sample()
                except Exception:
                    snap = None
                if snap is not None:
                    with self._lock:
                        self._latest = snap
                if (not hint_shown and self.hw is not None
                        and self.hw.access_denied):
                    hint_shown = True
                    print("hint: HWiNFO Shared Memory detected, but access "
                          "is denied — run the monitor as administrator "
                          "(llm_monitor.ps1 self-elevates) to get real CPU "
                          "package power.", flush=True)
                self._stop.wait(self._interval)
        threading.Thread(target=loop, daemon=True, name="sampler").start()

    def latest(self):
        with self._lock:
            return self._latest

    def set_interval(self, ms: int):
        """Switch sampling resolution at runtime (100..5000 ms).

        Also restarts the DRAM sampler with the matching uProf window, so
        short bursts become visible at 100 ms and the calm 1 s averages
        come back when switched off.
        """
        self._interval = max(0.1, min(5.0, ms / 1000.0))
        if self.dram is not None:
            try:
                self.dram.set_interval(int(self._interval * 1000))
            except Exception:
                pass

    def close(self):
        self._stop.set()
        if self.dram is not None:
            try:
                self.dram.close()
            except Exception:
                pass
        if self.hw is not None:
            try:
                self.hw.close()
            except Exception:
                pass

    def sample(self) -> dict:
        now = time.monotonic()
        dt = max(now - self._t, 1e-6)
        self._t = now

        cpu_pct = psutil.cpu_percent(interval=None)
        vm = psutil.virtual_memory()

        devices = []
        for dev in self.devices:
            h = dev["handle"]
            try:
                util = pynvml.nvmlDeviceGetUtilizationRates(h)
                mem = pynvml.nvmlDeviceGetMemoryInfo(h)
                rx = pynvml.nvmlDeviceGetPcieThroughput(
                    h, pynvml.NVML_PCIE_UTIL_RX_BYTES) * 1024.0
                tx = pynvml.nvmlDeviceGetPcieThroughput(
                    h, pynvml.NVML_PCIE_UTIL_TX_BYTES) * 1024.0
                pwr = pynvml.nvmlDeviceGetPowerUsage(h) / 1000.0  # mW -> W
                devices.append({"idx": dev["idx"], "name": dev["name"],
                                "cap": dev["cap"], "pct": util.gpu / 100,
                                "vram_used": mem.used, "vram_total": mem.total,
                                "rx": rx, "tx": tx, "pwr": pwr})
            except Exception:
                devices.append({"idx": dev["idx"], "name": dev["name"],
                                "cap": dev["cap"], "pct": None,
                                "vram_used": None, "vram_total": None,
                                "rx": None, "tx": None, "pwr": None})

        # non-NVIDIA GPUs (AMD/Intel/...): load + VRAM usage only
        if self.cg is not None:
            try:
                for i, e in enumerate(gpu_counters.collect(devices, self.cg,
                                                           self.cg_state)):
                    e["idx"] = len(self.devices) + i
                    devices.append(e)
            except Exception:
                pass

        disk = psutil.disk_io_counters(perdisk=True)
        if self.disk_order is None:
            self.disk_order = sorted(disk.keys())
        disks = []
        for key in self.disk_order:
            cur, old = disk.get(key), self._disk.get(key)
            r = w = 0.0
            if cur is not None and old is not None:
                r = max(0.0, cur.read_bytes - old.read_bytes) / dt
                w = max(0.0, cur.write_bytes - old.write_bytes) / dt
            disks.append({"key": key, "name": self.disk_names.get(key, key),
                          "read": r, "write": w})
        self._disk = disk
        disk_read = sum(d["read"] for d in disks)
        disk_write = sum(d["write"] for d in disks)

        dram_r = dram_w = None
        if self.dram is not None:
            try:
                d = self.dram.read()
                if d and d.get("rd") is not None:
                    dram_r = d["rd"] * 1e9
                    dram_w = (d.get("wr") or 0.0) * 1e9
            except Exception:
                pass

        # CPU package power: real via HWiNFO Shared Memory when running with
        # "Shared Memory Support" enabled; otherwise the load-scaled estimate
        cpu_pwr, cpu_pwr_est = None, True
        if self.hw is not None:
            try:
                w = self.hw.cpu_power_w()
                if w is not None:
                    cpu_pwr, cpu_pwr_est = w, False
            except Exception:
                pass
        if cpu_pwr is None:
            cpu_pwr = self.cpu_idle + (self.cpu_ppt - self.cpu_idle) \
                * cpu_pct / 100.0

        return {
            "ts": now,
            "version": self.VERSION,
            "win": _WIN,
            "cpu_pct": cpu_pct,
            "cpu_pwr": cpu_pwr,
            "cpu_pwr_est": cpu_pwr_est,
            "ram_used": vm.used, "ram_total": vm.total, "ram_pct": vm.percent / 100,
            "devices": devices,
            "disks": disks, "disk_read": disk_read, "disk_write": disk_write,
            "disk_max": self.disk_max,
            "dram_r": dram_r, "dram_w": dram_w,
            "dram_est": disk_read + disk_write
                        + sum(d["rx"] or 0 for d in devices)
                        + sum(d["tx"] or 0 for d in devices),
            "peak": self.peak,
            "refresh_ms": int(round(self._interval * 1000)),
        }


class Handler(BaseHTTPRequestHandler):
    state = None          # Sampler
    index_path = os.path.join(HERE, "index.html")

    def log_message(self, *args):          # keep the console quiet
        pass

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            try:
                with open(self.index_path, "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except OSError:
                self._send(500, b"index.html missing", "text/plain")
        elif path == "/api/sample":
            snap = self.state.latest() if self.state else None
            if snap is None:
                self._send(503, json.dumps({"error": "starting"}).encode(),
                           "application/json")
                return
            self._send(200, json.dumps(snap).encode(), "application/json")
        elif path == "/api/refresh":
            # /api/refresh?ms=100 .. 5000 — switch sampling resolution
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            ms = 1000
            for part in qs.split("&"):
                if part.startswith("ms="):
                    try:
                        ms = int(part[3:])
                    except ValueError:
                        pass
            ms = max(100, min(5000, ms))
            if self.state is not None:
                self.state.set_interval(ms)
            self._send(200, json.dumps({"ok": True, "interval_ms": ms}).encode(),
                       "application/json")
        elif path == "/api/stop":
            self._send(200, b'{"ok": true}', "application/json")
            def _exit():
                time.sleep(0.3)
                if self.state is not None:
                    try:
                        self.state.close()
                    except Exception:
                        pass
                os._exit(0)
            threading.Thread(target=_exit, daemon=True).start()
        else:
            self._send(404, b"not found", "text/plain")


def lan_ip() -> str:
    """Local IP address of this machine (sends nothing)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    # take over from any older monitor instance (web or ascii) before we
    # touch the uProf PMU or the port
    killed = kill_older_instances()
    if killed:
        print(f"stopped older monitor instance(s): "
              f"PID {', '.join(map(str, killed))}")
    ap = argparse.ArgumentParser(
        description=f"LLM communication web dashboard {Sampler.VERSION}")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="0.0.0.0",
                    help="bind address (default 0.0.0.0 — available in LAN; "
                         "use 127.0.0.1 for localhost only)")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--peak", type=float, default=51.2,
                    help="DRAM peak in GB/s (default 51.2; XMP 3600 -> 57.6)")
    ap.add_argument("--disk-max", type=float, default=7000.0,
                    help="max disk throughput in MB/s (default 7000)")
    ap.add_argument("--cpu-ppt", type=float, default=142.0,
                    help="CPU package power limit in W for the estimate "
                         "(default 142 = Ryzen 9 5950X PPT)")
    ap.add_argument("--cpu-idle", type=float, default=25.0,
                    help="CPU idle package power in W for the estimate")
    args = ap.parse_args()

    Handler.state = Sampler(args.peak * 1e9, args.disk_max * 1e6,
                            args.cpu_ppt, args.cpu_idle)
    psutil.cpu_percent(interval=None)      # warm-up: first call is meaningless
    Handler.state.sample()                 # prime disk deltas + DRAM sampler
    Handler.state.start()

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    ip = lan_ip() if args.host in ("0.0.0.0", "") else args.host
    print(f"LLM monitor {Sampler.VERSION}:")
    print(f"  this PC : http://localhost:{args.port}/")
    print(f"  in LAN  : http://{ip}:{args.port}/")
    print("  vibed by maciej@gmx.net")
    print("  (Ctrl+C to stop)")
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(
            f"http://localhost:{args.port}/")).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        # always release the uProf child (job object is the safety net, this
        # is the clean path: terminates the child and deletes its CSV)
        try:
            Handler.state.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()