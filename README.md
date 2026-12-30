# LLM Monitor v7.4.1 — web dashboard + ASCII version (Windows + Linux)

*vibed by maciej@gmx.net*

Live view of how data flows during LLM workloads: SSD → DRAM → PCIe → GPU,
with real DRAM bandwidth, per-branch utilization bars and a static legend.
Two flavours, same collector core and the same values/logic:

* **web dashboard** — `llm_monitor.ps1` → opens http://localhost:8765
  (STOP button in the toolbar shuts this instance down; a second toolbar
  button toggles the **sampling resolution** between 1 s averages
  (default) and ~100 ms windows for watching short bursts — uProf snaps
  the window to 112 ms on Zen 3; the version is shown in the top-left
  corner; compact centered layout, phone-friendly — no horizontal scrolling)
* **ASCII/terminal GUI** — `llm_monitor_ascii.ps1` (or `llm_monitor.ps1
  --ascii`) → rich TUI, no browser
  (always renders from the first line down; if the window is too small the
  bottom is cropped — no scroll drift, no reordered lines; version shown
  in the first line)

**Starting a new instance takes over:** if an older monitor is still
running (web or ASCII), the new one kills it automatically and continues —
you never end up with two instances fighting over the DRAM counters or
the port. The STOP button still shuts an instance down cleanly.

## How to run (no installation)

1. Right-click `llm_monitor.ps1` → **Run with PowerShell**
   (or: `powershell -ExecutionPolicy Bypass -File llm_monitor.ps1`).
   A **UAC prompt** may appear: the script relaunches itself elevated so it
   can read HWiNFO Shared Memory (real CPU power — see below). Clicking
   **No** is fine; everything still works, CPU power just shows as an
   estimate.
2. First run downloads the official embeddable Python 3.13.7 from python.org
   into `%LOCALAPPDATA%\llm_monitor` (once, ~11 MB, no installer, no registry).
3. The dashboard opens at http://localhost:8765 on this PC **and listens on
   0.0.0.0**, so other machines on the LAN can open
   http://<this-pc-ip>:8765 (the script prints the LAN URL at startup).
   On the first run Windows Firewall may ask for permission — allow it on
   the **private** network. Use `--host 127.0.0.1` to stay localhost-only.

## Requirements / notes

* Windows 10/11 x64.
* **DRAM bandwidth** uses AMDuProfPcm (AMD uProf). Without it the DRAM row
  falls back to an estimate marked `(est.)` with a warning on the page.
  If AMDuProfPcm is unavailable: run once as admin, or restart the
  "AMD uProf Driver Load Service" service / reboot to clear a stuck driver.
  **v6.2+ — no orphans, no folder locks:** the AMDuProfPcm child runs inside a
  Windows *job object* (`KILL_ON_JOB_CLOSE`), so the OS kills it no matter how
  the monitor dies (window closed, Ctrl+C, crash, Task Manager), and its
  working directory is `%TEMP%`, so it never locks the monitor's own folder.
  uProf is an optional booster: without it everything still works, DRAM just
  shows `(est.)`.
* **GPU metrics** — vendor-neutral since v6:
  * **NVIDIA**: NVML — load, VRAM used/total, PCIe rx/tx, power (real).
    Multiple GPUs supported.
  * **AMD / Intel / any WDDM GPU**: standard Windows performance counters
    (`gpu_counters.py`, PDH): load (busiest engine, Task-Manager style) and
    VRAM *usage*. PCIe rx/tx and power have **no user-space counter source**
    for these vendors and show N/A — they are never faked. VRAM *total* is
    attempted from WMI `AdapterRAM`, which wraps above 4 GiB, so for modern
    cards it is often unknown (usage-only display). A non-NVIDIA GPU appears
    in the list once it shows real activity and stays (as idle) afterwards.
    (Device-to-device P2P/NVLink traffic is NOT visible via NVML — it would
    need NVIDIA DCGM; such traffic simply isn't counted here.)
* **Power**:
  * **GPU** — real for NVIDIA (NVML); N/A for AMD/Intel (no counter source).
  * **CPU package power — real via HWiNFO (optional, any vendor).** If
    HWiNFO (https://www.hwinfo.com) is **running** with Shared Memory
    enabled, the monitor reads the real CPU package power from it (no
    driver of ours, no install on our side). The header then shows
    `P 138.2 W` with no suffix. One-time setup in HWiNFO:
    1. open HWiNFO in **sensors-only** mode,
    2. in the sensors window open **Settings** and enable
       **“Shared Memory Support”** (scope Global),
    3. **restart HWiNFO** — the shared-memory mapping is only created at
       startup,
    4. the monitor picks it up within ~10 s (no restart of the monitor
       needed; it retries automatically).
    * **Admin rights:** HWiNFO creates the mapping with an admin-only
      security descriptor, so the monitor must run **elevated** to read
      it — that is why `llm_monitor.ps1` self-elevates (one UAC prompt).
      Without elevation the value stays an estimate and the console shows
      a one-line hint explaining this.
    * Caveats (all degrade gracefully to the estimate, marked `(est.)`):
      HWiNFO not running / option off / closed → `(est.)` — closing HWiNFO
      is detected within ~5 s (the mapping is re-checked by name, so a
      frozen buffer can never linger);
      the free HWiNFO version stops publishing shared memory after ~12 h
      of uptime — reopen HWiNFO and the real value returns automatically.
    * LibreHardwareMonitor is an open-source alternative in the same
      category (it also needs its own kernel driver + admin install and
      exposes sensors via WMI/web server); it is NOT used here — HWiNFO
      Shared Memory is the lighter option since HWiNFO is already running.
  * Without HWiNFO: CPU power is an **estimate** (`(est.)`) — real socket
    power on AMD requires the HSMP driver (EPYC/server; not present on
    AM4/AM5 desktops). Model: idle → PPT scaled by load; tune with
    `--cpu-ppt` (default 142 W = Ryzen 9 5950X PPT) and `--cpu-idle` (25 W).
* Options: `--port`, `--host`, `--peak <GB/s>` (DRAM peak; XMP 3600 → 57.6),
  `--disk-max <MB/s>` (disk capacity for % bars, default 7000),
  `--cpu-ppt <W>` / `--cpu-idle <W>` (CPU power estimate model),
  `--no-browser`.

## Linux

The monitor runs on Linux too (Python 3.9+, no admin rights needed):

```bash
./llm_monitor.sh           # web dashboard  (http://localhost:8765)
./llm_monitor.sh --ascii   # ASCII terminal GUI
```

If your archive extractor drops the executable bit:
`chmod +x llm_monitor.sh` — or just run `bash llm_monitor.sh`.

On first run the script creates a local `.venv` and installs `psutil` —
the only dependency with a compiled part (`rich` + `pynvml` are bundled).

What works and what degrades compared to Windows:

| source | Linux status |
|---|---|
| CPU / RAM / disk / processes | ✅ full (psutil) |
| NVIDIA GPU load, VRAM, PCIe, power | ✅ full via NVML (NVIDIA driver required) |
| AMD / Intel GPU | ⚠️ N/A — the PDH counters are Windows-only |
| real DRAM bandwidth | ⚠️ only with AMD uProf for Linux (`AMDuProfPcm` on PATH, or `AMDPROF_PCM=/path/to/binary`); otherwise `(est.)` |
| real CPU package power | ❌ `(est.)` — HWiNFO Shared Memory is Windows-only |

Works under WSL2 as well — the dashboard is reachable from the Windows
browser at `http://localhost:8765`.

## Files

* `llm_monitor.ps1`        — bootstrap: embeddable Python + web dashboard
* `llm_monitor_ascii.ps1`  — bootstrap: embeddable Python + ASCII GUI
* `app.py`                 — web server + collectors (stdlib + bundled deps)
* `ascii_app.py`           — terminal GUI (rich), same collectors
* `index.html`             — dashboard UI
* `gpu_counters.py`        — AMD/Intel GPU metrics via Windows PDH counters
* `hwinfo_shm.py`          — real CPU power from HWiNFO Shared Memory (optional)
* `guard.py`               — new instance takes over from the older one
* `uprof_dram3.py`         — DRAM sampler (AMDuProfPcm child + CSV tail)
* `lib/`                   — bundled dependencies: psutil, pynvml, rich

## License

MIT — see `LICENSE`. Bundled third-party libraries (psutil, pynvml, rich)
keep their own licenses — see `NOTICE`.