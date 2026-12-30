# -*- coding: utf-8 -*-
"""
llm_monitor v7 (ASCII / TUI) — LLM communication monitoring, no browser.
Author: maciej@gmx.net

Runs on the portable "embeddable" Python downloaded by
llm_monitor_ascii.ps1 (no installation). Third-party deps live in ./lib
(psutil, pynvml, rich); DRAM bandwidth comes from AMDuProfPcm.

DRAM bandwidth is shown in DECIMAL GB/s (uProf / HWiNFO convention);
disk and PCIe rates in binary units. NVIDIA GPUs come from NVML (full
metrics); AMD/Intel GPUs from Windows PDH counters (gpu_counters.py):
load + VRAM usage, PCIe/power N/A (no counter source). Multiple GPUs
are supported: GPU 0 stays in the pipeline diagram, additional GPUs
appear in a Devices table; every GPU gets its own rows in the branch
table. The live view always renders from the first line down and crops
the bottom when the window is too small (no scrolling artifacts).

Usage:
    python ascii_app.py [--interval 1] [--once] [--peak 51.2] [--disk-max 7000]
                        [--cpu-ppt 142] [--cpu-idle 25]
"""

import argparse
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
VERSION = "v7.4.1"
# Windows: bundled lib/ first; Linux: venv psutil wins, lib/ appended last
# (the bundled psutil binary is Windows-only; rich/pynvml are pure Python).
_WIN = sys.platform == "win32"
for p in (HERE, os.path.join(HERE, "lib")):
    if p not in sys.path:
        if _WIN:
            sys.path.insert(0, p)
        else:
            sys.path.append(p)

try:
    import psutil  # noqa: E402
except ImportError:
    sys.exit("psutil is required — start via ./llm_monitor.sh --ascii "
             "(or: pip install psutil)")
import pynvml  # noqa: E402
from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from uprof_dram3 import DramSampler

import hwinfo_shm
from guard import kill_older_instances

try:
    import gpu_counters
except Exception:
    gpu_counters = None

BOX_W = 16          # inner box width
GAP = 18            # corridor between diagram boxes
FLOW_H = 4          # box content height (rows)
GEN_GTPS = {1: 2.5, 2: 5.0, 3: 8.0, 4: 16.0, 5: 32.0, 6: 64.0}

console = Console()

# ---------------------------------------------------------------- helpers

def rate(bps: float) -> str:
    x = abs(bps)
    if x < 1000:
        return f"{bps:.0f} B/s"
    if x < 1024 ** 2:
        return f"{bps / 1024:.1f} KB/s"
    if x < 1024 ** 3:
        return f"{bps / 1024 ** 2:.1f} MB/s"
    return f"{bps / 1024 ** 3:.2f} GB/s"


def rate_gbs(bps: float) -> str:
    """Decimal GB/s — memory-bandwidth convention (uProf / HWiNFO)."""
    return f"{bps / 1e9:.2f} GB/s"


def rate_gbs1(bps: float) -> str:
    """Same as rate_gbs, one decimal (fits the diagram box)."""
    return f"{bps / 1e9:.1f} GB/s"


def rate_short(bps: float) -> str:
    x = abs(bps)
    if x < 1000:
        return f"{bps:.0f}B"
    if x < 1024 ** 2:
        return f"{bps / 1024:.0f}KB"
    if x < 1024 ** 3:
        return f"{bps / 1024 ** 2:.1f}MB"
    return f"{bps / 1024 ** 3:.2f}GB"


def pct_str(frac: float) -> str:
    p = frac * 100
    if p >= 99.95:
        return "100.0%" if p <= 100.05 else "100%+"
    return f"{p:.1f}%"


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

# ---------------------------------------------------------------- sampler

class Sampler:
    def __init__(self, peak_bps: float, disk_max_bps: float,
                 cpu_ppt: float = 142.0, cpu_idle: float = 25.0):
        self.peak = peak_bps
        self.disk_max = disk_max_bps
        # CPU package power model (no real counter on AM4 desktop without
        # the AMD HSMP driver — that is an EPYC/server feature)
        self.cpu_ppt = cpu_ppt
        self.cpu_idle = cpu_idle

        self.dram = None
        try:
            d = DramSampler()
            self.dram = d if d.exe else None
        except Exception:
            self.dram = None

        # real CPU package power from HWiNFO Shared Memory when available;
        # None => the estimate is used, marked (est.)
        try:
            self.hw = hwinfo_shm.HwInfoShm()
        except Exception:
            self.hw = None

        self.devices = []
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

        # CPU package power: real via HWiNFO Shared Memory when available,
        # otherwise the load-scaled estimate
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
            "cpu_pct": cpu_pct,
            "cpu_pwr": cpu_pwr,
            "cpu_pwr_est": cpu_pwr_est,
            "ram_pct": vm.percent / 100,
            "ram_used": vm.used, "ram_total": vm.total,
            "devices": devices, "disks": disks,
            "disk_read": disk_read, "disk_write": disk_write,
            "disk_max": self.disk_max,
            "dram_r": dram_r, "dram_w": dram_w,
            "dram_est": disk_read + disk_write
                        + sum(d["rx"] or 0 for d in devices)
                        + sum(d["tx"] or 0 for d in devices),
            "peak": self.peak,
        }

# ---------------------------------------------------------------- diagram

def _box(title: str, lines: list, style: str) -> Panel:
    lines = list(lines)[:FLOW_H]
    while len(lines) < FLOW_H:
        lines.append(Text(""))
    g = Table.grid(padding=(0, 1))
    for ln in lines:
        g.add_row(ln)
    return Panel(g, title=title[:BOX_W + 2], border_style=style,
                 width=BOX_W + 4, padding=(0, 1))


def _edge(top_label: str, bot_label: str, top_style: str, bot_style: str) -> Text:
    """Corridor as a single Text (no Table auto-resize — arrows never clipped)."""
    t = Text()
    t.append(top_label.center(GAP) + "\n", style=top_style)
    t.append(("►" + "─" * (GAP - 1)).center(GAP) + "\n", style=top_style)
    t.append(bot_label.center(GAP) + "\n", style=bot_style)
    t.append(("─" * (GAP - 1) + "◄").center(GAP), style=bot_style)
    return t


def rate_taget(bps: float) -> str:
    """Very compact form for diagram edges (max ~7 chars)."""
    x = abs(bps)
    if x < 1000:
        return f"{bps:.0f}B"
    if x < 1024 ** 2:
        return f"{bps / 1024:.0f}KB"
    if x < 1024 ** 3:
        return f"{bps / 1024 ** 2:.1f}MB"
    return f"{bps / 1024 ** 3:.2f}GB"


def _edge_label(prefix: str, value: float, frac: float) -> str:
    """'read 1.2MB 23%' — fits within GAP characters."""
    p = min(frac * 100, 100.0)
    s = f"{prefix} {rate_taget(value)} {p:.0f}%"
    return s.center(GAP)[:GAP]

# ----------------------------------------------------------------- render ---

def render(s: dict) -> Group:
    dram_real = s["dram_r"] is not None
    dram_tot = (s["dram_r"] + (s["dram_w"] or 0)) if dram_real else s["dram_est"]
    dram_frac = dram_tot / s["peak"]
    devs = s["devices"]
    multi = len(devs) > 1

    # ---------- header: two fixed-width rows + power at the end ----------
    def head_row(lab, p1, rlab, p2, vals, pwr, est):
        pwr_s = (f"[bold]P {pwr:>7.1f} W[/]" if pwr is not None
                 else "[bold]P     N/A[/]")
        if est and pwr is not None:
            pwr_s += "[dim] (est.)[/]"
        return Text.from_markup(
            f"[bold]{lab:<4}[/] {p1:>5}%   [bold]{rlab:<5}[/] {p2:>5}%  "
            f"[dim]{vals:<17}[/]{pwr_s}")

    head = Table.grid(padding=(0, 2))
    head.add_column()
    head.add_row(head_row(
        "CPU", f"{s['cpu_pct']:5.1f}", "RAM",
        f"{s['ram_pct'] * 100:5.1f}",
        f"({s['ram_used'] / 2 ** 30:.0f}/{s['ram_total'] / 2 ** 30:.0f} GiB)",
        s["cpu_pwr"], s.get("cpu_pwr_est", True)))
    if devs:
        for i, d in enumerate(devs):
            label = f"GPU{i}" if multi else "GPU"
            vlabel = f"VRAM{i}" if multi else "VRAM"
            if d["vram_used"] is None:
                v_pct, v_vals = "  N/A", "N/A"
            elif d["vram_total"]:
                v_pct = f"{d['vram_used'] / d['vram_total'] * 100:5.1f}"
                v_vals = (f"({d['vram_used'] / 2 ** 30:.1f}/"
                          f"{d['vram_total'] / 2 ** 30:.1f} GiB)")
            else:
                v_pct = "    —"
                v_vals = f"({d['vram_used'] / 2 ** 30:.1f} GiB)"
            head.add_row(head_row(
                label,
                "  N/A" if d["pct"] is None else f"{d['pct'] * 100:5.1f}",
                vlabel, v_pct, v_vals,
                d["pwr"], False))
    else:
        head.add_row(head_row("GPU", "  N/A", "VRAM", "  N/A", "N/A",
                              None, False))

    # ---------- SSD / DRAM / GPU boxes ----------
    ssd_box = _box("SSD / NVMe", [
        Text(f"↑ {rate_short(s['disk_read'])}",
             style="green" if s["disk_read"] > 1e5 else "grey50"),
        Text(f"↓ {rate_short(s['disk_write'])}",
             style="yellow" if s["disk_write"] > 1e5 else "grey50"),
        Text(f"max {rate_short(s['disk_max'])}", style="grey37"),
    ], "cyan")

    dram_lines = [
        Text(f"R {rate_gbs1(s['dram_r']) if dram_real else rate_gbs1(s['dram_est'])}",
             style="green"),
        Text(f"W {rate_gbs1(s['dram_w']) if dram_real else '—'}", style="yellow"),
        Text(f"{dram_frac * 100:.0f}% peak{'*' if not dram_real else ''}",
             style="magenta"),
        Text(f"{s['ram_used'] / 2 ** 30:.0f}/{s['ram_total'] / 2 ** 30:.0f} GiB RAM",
             style="grey50"),
    ]
    dram_box = _box("DRAM", dram_lines, "magenta")

    if devs:
        d0 = devs[0]
        gpu_title = ("GPU 0" if multi else d0["name"])
        if d0["pct"] is None:
            gpu_lines = [Text("GPU N/A", style="grey50"),
                         Text("VRAM N/A", style="grey50")]
        else:
            gpu_lines = [
                Text(f"GPU {d0['pct'] * 100:.0f}%",
                     style="bold green" if d0["pct"] > 0.2 else "grey50"),
                Text(f"VRAM {d0['vram_used'] / 2 ** 30:.1f}"
                     + (f"/{d0['vram_total'] / 2 ** 30:.1f}G"
                        if d0["vram_total"] else "G"), style="grey50"),
            ]
        gpu_box = _box(gpu_title, gpu_lines, "green")
    else:
        gpu_box = _box("GPU", [Text("GPU N/A", style="grey50")] * 3, "grey50")

    # ---------- corridors ----------
    rd_on = s["disk_read"] > 1e6
    wr_on = s["disk_write"] > 1e6
    edge_ssd = _edge(
        _edge_label("read", s["disk_read"], s["disk_read"] / s["disk_max"]),
        _edge_label("write", s["disk_write"], s["disk_write"] / s["disk_max"]),
        "green" if rd_on else "grey37",
        "yellow" if wr_on else "grey37")

    if devs and devs[0]["rx"] is not None:
        d0 = devs[0]
        rx_on, tx_on = d0["rx"] > 1e7, d0["tx"] > 1e7
        edge_pcie = _edge(
            _edge_label("rx", d0["rx"], d0["rx"] / d0["cap"]),
            _edge_label("tx", d0["tx"], d0["tx"] / d0["cap"]),
            "bold blue" if rx_on else "grey37",
            "bold cyan" if tx_on else "grey37")
    else:
        edge_pcie = _edge("rx N/A", "tx N/A", "grey37", "grey37")

    diagram = Table.grid(padding=(0, 0))
    diagram.add_row(ssd_box, edge_ssd, dram_box, edge_pcie, gpu_box)

    # ---------- extra devices (only when more than one GPU) ----------
    extra = None
    if multi:
        extra = Table(title="Devices (additional GPUs)", show_edge=False,
                      pad_edge=False)
        extra.add_column("device")
        extra.add_column("GPU", justify="right")
        extra.add_column("VRAM", justify="right")
        extra.add_column("PCIe rx", justify="right")
        extra.add_column("PCIe tx", justify="right")
        for d in devs[1:]:
            extra.add_row(
                d["name"],
                "N/A" if d["pct"] is None else f"{d['pct'] * 100:.0f}%",
                "N/A" if d["vram_used"] is None else
                (f"{d['vram_used'] / 2 ** 30:.1f}/"
                 f"{d['vram_total'] / 2 ** 30:.1f} GiB" if d["vram_total"]
                 else f"{d['vram_used'] / 2 ** 30:.1f} GiB"),
                "N/A" if d["rx"] is None else
                f"{rate(d['rx'])} ({pct_str(min(d['rx'] / d['cap'], 1.0))})",
                "N/A" if d["tx"] is None else
                f"{rate(d['tx'])} ({pct_str(min(d['tx'] / d['cap'], 1.0))})")

    # ---------- branch table (fixed rows; CPU compute last) ----------
    tbl = Table(show_header=True, header_style="bold dim", show_edge=False,
                pad_edge=False)
    tbl.add_column("", width=1)
    tbl.add_column("branch", width=16)
    tbl.add_column("carries", min_width=34)
    tbl.add_column("value", justify="right", width=14)
    tbl.add_column("% of link", width=21)
    tbl.add_column("", justify="right", width=7)

    def row(name, desc, val, mx, color, active, val_text):
        frac = min(val / mx, 1.0) if mx else 0.0
        dot = "●" if active else "○"
        style = color if active else "dim"
        filled = int(frac * 20)
        bar_color = color if frac < .6 else "yellow" if frac < .85 else "red"
        bar_s = (f"[{bar_color}]{'█' * filled}[/][dim]"
                 f"{'░' * (20 - filled)}[/]")
        tbl.add_row(
            Text(dot, style=style), Text(name, style=style),
            Text(desc, style="dim" if not active else "white"),
            Text(val_text, style=style), Text.from_markup(bar_s),
            Text((pct_str(val / mx) + ("+" if val / mx > 1 else "")) if mx
                 else "", style=style))

    dram_desc = "memory controller" + ("" if dram_real else " (est.)")
    row("SSD → RAM", "read — model weights from disk",
        s["disk_read"], s["disk_max"], "green", rd_on, rate(s["disk_read"]))
    row("RAM → SSD", "write — checkpoint / swap",
        s["disk_write"], s["disk_max"], "yellow", wr_on, rate(s["disk_write"]))
    for d in devs:
        sfx = str(d["idx"]) if multi else ""
        row(f"RAM → GPU{sfx}", "PCIe rx — upload to VRAM",
            d["rx"] or 0, d["cap"], "blue", bool(d["rx"] and d["rx"] > 1e7),
            "N/A" if d["rx"] is None else rate(d["rx"]))
        row(f"GPU{sfx} → RAM", "PCIe tx — download from VRAM",
            d["tx"] or 0, d["cap"], "cyan", bool(d["tx"] and d["tx"] > 1e7),
            "N/A" if d["tx"] is None else rate(d["tx"]))
    row("DRAM R+W", dram_desc, dram_tot, s["peak"], "magenta",
        dram_frac > .15, rate_gbs(dram_tot) + ("" if dram_real else " (est.)"))
    row("CPU compute", "CPU cores", s["cpu_pct"], 100.0, "orange1",
        s["cpu_pct"] > 5, f"{s['cpu_pct']:.1f}%")
    for d in devs:
        sfx = str(d["idx"]) if multi else ""
        row(f"GPU{sfx} compute", "GPU cores", d["pct"] or 0, 1.0, "red",
            bool(d["pct"] is not None and d["pct"] > .05),
            "N/A" if d["pct"] is None else f"{d['pct'] * 100:.1f}%")

    # ---------- disks ----------
    dtbl = Table(show_header=True, header_style="bold dim", show_edge=False,
                 pad_edge=False)
    dtbl.add_column("disk", ratio=2)
    dtbl.add_column("read", justify="right", width=12)
    dtbl.add_column("write", justify="right", width=12)
    for d in s["disks"]:
        on = d["read"] > 1e6 or d["write"] > 1e6
        dtbl.add_row(
            Text(d["name"], style="white" if on else "dim"),
            Text(rate(d["read"]), style="green" if d["read"] > 1e6 else "dim"),
            Text(rate(d["write"]), style="yellow" if d["write"] > 1e6 else "dim"))

    legend = Text.assemble(
        ("\nLEGEND (static)\n", "bold"),
        ("  green  ", "green"), ("SSD → RAM  ", "dim"),
        ("read from disk — loading model weights into RAM\n", "dim"),
        ("  yellow ", "yellow"), ("RAM → SSD  ", "dim"),
        ("write to disk — checkpoint, session, swap\n", "dim"),
        ("  blue   ", "blue"), ("RAM → GPU(n)  ", "dim"),
        ("upload to VRAM over PCIe — typical with CPU-offload\n", "dim"),
        ("  cyan   ", "cyan"), ("GPU(n) → RAM  ", "dim"),
        ("download from VRAM — tokens/results back to host\n", "dim"),
        ("  magenta", "magenta"), (" DRAM R+W  ", "dim"),
        ("total traffic through the memory controller (decimal GB/s)\n", "dim"),
        ("  orange ", "orange1"), ("CPU compute  ", "dim"),
        ("CPU load (power: real via HWiNFO on Windows, estimate elsewhere)\n", "dim"),
        ("  red    ", "red"), ("GPU(n) compute  ", "dim"),
        ("GPU compute-unit load (power: NVIDIA real via NVML, "
         "AMD/Intel n/a)\n", "dim"),
        ("arrows: data-flow direction · ●/○: branch active/idle · "
         "bar max = 100% of link\n", "dim"),
        ("* DRAM estimated when AMDuProfPcm is unavailable"
         if not dram_real else "", "yellow"),
    )

    warn = Text()
    if not dram_real:
        if _WIN:
            warn.append("* DRAM estimated — AMDuProfPcm unavailable (another "
                        "client holding the counters? If this persists, "
                        "restart the 'AMD uProf Driver Load Service' service "
                        "as admin, or reboot)\n", style="yellow")
        else:
            warn.append("* DRAM estimated — AMDuProfPcm unavailable (install "
                        "AMD uProf for Linux and put AMDuProfPcm on PATH, "
                        "or set AMDPROF_PCM=/path/to/binary)\n",
                        style="yellow")
    if not devs:
        gpu_src = ("NVIDIA via NVML, AMD/Intel via Windows counters" if _WIN
                   else "NVIDIA via NVML — AMD/Intel counters are Windows-only")
        warn.append("No GPU detected (%s) — GPU sections show N/A.\n" % gpu_src,
                    style="yellow")

    body = [
        Text.from_markup(
            f"[dim]llm_monitor {VERSION} — SSD → DRAM → PCIe → GPU[/]"),
        head, Text(),
        Text.from_markup("[bold]data flow[/]", style="bold dim"), Text(),
        Text("  "), diagram,
    ]
    if extra is not None:
        body.extend([Text(), extra])
    body.extend([
        Text.from_markup("\n[bold]communication branches[/] "
                         "[dim](● active / ○ idle)[/]", style="bold dim"),
        Text("  "), tbl,
        Text.from_markup("\n[bold]disks[/] [dim]stable order[/]",
                         style="bold dim"),
        Text("  "), dtbl, legend,
    ])
    if warn.plain:
        body.append(warn)
    body.append(Text.from_markup(
        "\nvibed by [bold][link=mailto:maciej@gmx.net]maciej@gmx.net[/][/]",
        style="yellow"))
    return Group(*body)

# -------------------------------------------------------------------- main

def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    ap = argparse.ArgumentParser(
        description=f"LLM communication monitor {VERSION} (ASCII)")
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--once", action="store_true",
                    help="print a single snapshot and exit")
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

    # take over from any older monitor instance (web or ascii)
    killed = kill_older_instances()
    if killed:
        console.print(f"[dim]stopped older monitor instance(s): "
                      f"PID {', '.join(map(str, killed))}[/]")

    smp = Sampler(args.peak * 1e9, args.disk_max * 1e6, args.cpu_ppt,
                  args.cpu_idle)
    psutil.cpu_percent(interval=None)
    try:
        smp.sample()
        _hint = [False]
        def hw_hint():
            if not _hint[0] and smp.hw is not None and smp.hw.access_denied:
                _hint[0] = True
                console.print("[yellow]hint: HWiNFO Shared Memory detected "
                              "but access denied — run as administrator (the "
                              ".ps1 self-elevates) for real CPU power.[/]"
                              )
        hw_hint()
        if args.interval <= 0 or args.once:
            time.sleep(5)  # let the rates settle for a meaningful snapshot
            console.print(render(smp.sample()))
            return
        # Live(screen=True): alternate buffer, always redraws from the first
        # line and crops the bottom when content is taller than the window
        # (no scroll drift, no wrapped "last lines first" artifacts).
        with Live(console=console, screen=True, auto_refresh=False) as live:
            while True:
                hw_hint()
                live.update(render(smp.sample()), refresh=True)
                time.sleep(args.interval)
    except KeyboardInterrupt:
        console.print("\n[dim]stopped[/]")
    finally:
        if smp.dram is not None:
            smp.dram.close()
        if smp.hw is not None:
            try:
                smp.hw.close()
            except Exception:
                pass


if __name__ == "__main__":
    main()