"""Vendor-neutral GPU metrics via Windows PDH performance counters (v6).
Author: maciej@gmx.net

NVML covers NVIDIA only. This layer covers any WDDM GPU (AMD, Intel, ...)
using standard Windows counters, so the app also works on AMD/Intel machines:

  * ``GPU Engine\\Utilization Percentage``      per-process/engine utilisation;
    aggregated per adapter (LUID) as the busiest engine (Task-Manager style).
  * ``GPU Adapter Memory\\Dedicated Usage``     VRAM usage in bytes per adapter.

Not available for non-NVIDIA GPUs — shown as N/A, never faked:
  * PCIe rx/tx throughput and GPU power (no user-space counter exists).
  * VRAM total is attempted from Win32_VideoController.AdapterRAM, which is
    a uint32 and wraps above 4 GiB -> often unknown for modern cards.

Counter object names are English on every locale tested; if a counter is
missing the layer disables itself and simply reports no extra devices.

All pdh calls are wrapped: a failure can never crash the app.
"""

from __future__ import annotations

import ctypes
import re
import subprocess
import time
from ctypes import byref, create_string_buffer, wintypes

PDH_FMT_DOUBLE = 0x00000200

ENGINE_COUNTER = r"\GPU Engine(*)\Utilization Percentage"
ADAPTER_COUNTER = r"\GPU Adapter Memory(*)\Dedicated Usage"

_LUID_RE = re.compile(r"luid_(0x[0-9a-fA-F]+)_(0x[0-9a-fA-F]+)_phys_(\d+)")

# WMI names that are definitely not a discrete GPU we want to show
_SKIP_NAME_PARTS = ("nvidia", "geforce", "quadro", "rtx", "gtx", "tesla",
                    "basic", "microsoft", "remote", "usb", "virtual")


class _CounterValue(ctypes.Structure):
    _fields_ = [
        ("CStatus", wintypes.LONG),
        ("_pad", wintypes.LONG),          # the value union is 8-byte aligned
        ("doubleVal", wintypes.DOUBLE),
    ]


class _CounterValueItem(ctypes.Structure):
    _fields_ = [
        ("szName", wintypes.LPCWSTR),
        ("FmtValue", _CounterValue),
    ]


def _luid_key(instance_name: str):
    m = _LUID_RE.search(instance_name or "")
    if not m:
        return None
    return "%s_%s_%s" % (m.group(1).lower(), m.group(2).lower(), m.group(3))


def aggregate(engine_items, adapter_items):
    """Pure aggregation (testable without pdh).

    engine_items / adapter_items: iterable of (instance_name, value).
    Returns {luid_key: {"util": pct, "vram_used": bytes}} for adapters that
    show real activity (an engine instance above a small noise floor, or
    VRAM in use). Engine instances with ~0% (e.g. render-node mirrors that
    a runtime touches without using them) stay hidden.
    """
    out = {}
    for name, val in engine_items:
        key = _luid_key(name)
        if key is None:
            continue
        d = out.setdefault(key, {"util": 0.0, "vram_used": 0.0, "seen": False})
        if val > d["util"]:
            d["util"] = val
        if val > 0.05:
            d["seen"] = True
    for name, val in adapter_items:
        key = _luid_key(name)
        if key is None:
            continue
        d = out.setdefault(key, {"util": 0.0, "vram_used": 0.0, "seen": False})
        d["vram_used"] = max(d["vram_used"], float(val))
        if val > 0:
            d["seen"] = True
    return {k: v for k, v in out.items() if v["seen"]}


class CounterGpu:
    """PDH reader for the two GPU counters. Degrades to 'no devices' on error."""

    def __init__(self):
        self._ok = False
        self._pdh = None
        self._q = None
        self._eng = None
        self._mem = None
        self.seen_luids = set()
        self._names = {}
        try:
            self._open()
        except Exception:
            self._ok = False

    # -- pdh plumbing ------------------------------------------------------
    def _open(self):
        pdh = ctypes.WinDLL("pdh")
        pdh.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_ulonglong,
                                      ctypes.POINTER(ctypes.c_void_p)]
        pdh.PdhCloseQuery.argtypes = [ctypes.c_void_p]
        pdh.PdhAddCounterW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR,
                                       ctypes.c_ulonglong,
                                       ctypes.POINTER(ctypes.c_void_p)]
        pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
        pdh.PdhGetFormattedCounterArrayW.argtypes = [
            ctypes.c_void_p, wintypes.ULONG,
            ctypes.POINTER(wintypes.ULONG), ctypes.POINTER(wintypes.ULONG),
            ctypes.c_void_p]

        q = ctypes.c_void_p()
        if pdh.PdhOpenQueryW(None, 0, byref(q)) != 0 or not q:
            return
        eng = ctypes.c_void_p()
        mem = ctypes.c_void_p()
        ok_e = pdh.PdhAddCounterW(q, ENGINE_COUNTER, 0, byref(eng)) == 0 and bool(eng)
        ok_m = pdh.PdhAddCounterW(q, ADAPTER_COUNTER, 0, byref(mem)) == 0 and bool(mem)
        if not (ok_e or ok_m):
            pdh.PdhCloseQuery(q)
            return
        self._pdh, self._q = pdh, q
        self._eng = eng if ok_e else None
        self._mem = mem if ok_m else None
        self._ok = True

    def _read_array(self, handle):
        """Return [(instance_name, double), ...] for a wildcard counter."""
        pdh = self._pdh
        buf_size = wintypes.ULONG(0)
        item_count = wintypes.ULONG(0)
        # first call with NULL buffer: discover required size / item count
        pdh.PdhGetFormattedCounterArrayW(handle, PDH_FMT_DOUBLE,
                                         byref(buf_size), byref(item_count), None)
        if not buf_size.value or not item_count.value:
            return []
        buf = create_string_buffer(buf_size.value)
        if pdh.PdhGetFormattedCounterArrayW(handle, PDH_FMT_DOUBLE,
                                            byref(buf_size), byref(item_count),
                                            buf) != 0:
            return []
        items = (_CounterValueItem * item_count.value).from_buffer(buf)
        return [(it.szName or "", it.FmtValue.doubleVal)
                for it in items if it.FmtValue.CStatus == 0]

    # -- public API ---------------------------------------------------------
    @property
    def available(self) -> bool:
        return self._ok

    def sample(self):
        """Return {luid_key: {"util", "vram_used"}} for active adapters."""
        if not self._ok:
            return {}
        try:
            self._pdh.PdhCollectQueryData(self._q)
            eng = self._read_array(self._eng) if self._eng else []
            mem = self._read_array(self._mem) if self._mem else []
            data = aggregate(eng, mem)
            self.seen_luids.update(data.keys())
            return data
        except Exception:
            return {}

    def remember_names(self, luid_to_name):
        for k, v in luid_to_name.items():
            self._names.setdefault(k, v)

    def has_name(self, luid_key) -> bool:
        return luid_key in self._names

    def name_for(self, luid_key) -> str:
        return self._names.get(luid_key) or "GPU adapter"


def video_controllers():
    """[(name, adapter_ram_bytes_or_None), ...] via Win32_VideoController.

    AdapterRAM is a uint32 and wraps above 4 GiB; values that look wrapped
    or zero are reported as None (unknown).

    Returns None when the WMI lookup itself failed — callers must treat
    that as "retry later", distinct from an empty list ("no controllers").
    """
    out = []
    try:
        ps = ("Get-CimInstance Win32_VideoController | ForEach-Object { "
              '"{0}`t{1}" -f $_.Name, $_.AdapterRAM }')
        raw = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", ps],
            text=True, timeout=20)
        for line in raw.splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            name = parts[0].strip()
            if not name:
                continue
            try:
                ram = int(parts[1].strip() or 0)
            except ValueError:
                ram = 0
            if ram <= 0 or ram >= 0xFFE00000:
                # zero, or a wrapped value just under 4 GiB (uint32 wrap:
                # 8/12/16 GiB cards report ~4 GiB - 1 MiB)
                ram = None
            out.append((name, ram))
    except Exception:
        return None
    return out


def collect(nvml_devices, cg, state):
    """Merge counter data into the device list (shared by web + ASCII).

    nvml_devices: list of device dicts already sampled via NVML (used to
    recognise and exclude the NVIDIA LUIDs — there is no LUID mapping otherwise).
    cg: CounterGpu instance.
    state: dict kept by the caller with keys
        "nvml_luids": set, "vram_totals": {luid: bytes_or_None},
        "named_at": float (throttle for WMI lookups).

    Returns a list of NEW device dicts (non-NVIDIA GPUs):
        {name, pct, vram_used, vram_total, cap: None, rx: None, tx: None,
         pwr: None}
    """
    cg_data = cg.sample()

    nvml_used = [(d.get("vram_used") or 0.0) for d in nvml_devices]

    def matches_nvml(key):
        used = cg_data.get(key, {}).get("vram_used", 0.0)
        for nu in nvml_used:
            if abs(nu - used) <= max(0.15 * max(nu, used, 1.0), 64 << 20):
                return True
        return False

    for key in list(cg_data.keys()):
        if matches_nvml(key):
            state["nvml_luids"].add(key)

    # ---- naming: zip unnamed non-NVIDIA LUIDs with WMI video controllers ----
    # The GPU Engine counters enumerate EVERY WDDM adapter, including
    # software/mirror ones (e.g. the Microsoft Basic Render Driver) that are
    # not real GPUs. A LUID is only shown when WMI confirms a matching
    # display controller; otherwise it is rejected for good, so a phantom
    # row can never appear (and stick) next to the real devices.
    rejected = state.setdefault("rejected_luids", set())
    unnamed = [k for k in sorted(cg.seen_luids)
               if k not in state["nvml_luids"] and not cg.has_name(k)
               and k not in rejected]
    if unnamed and cg_data and time.monotonic() - state.get("named_at", 0.0) > 5.0:
        state["named_at"] = time.monotonic()
        all_vids = video_controllers()
        if all_vids is not None:      # None = WMI lookup failed; retry next tick
            vids = [(n, r) for (n, r) in all_vids
                    if not any(p in n.lower() for p in _SKIP_NAME_PARTS)]
            for i, key in enumerate(unnamed):
                if i < len(vids):
                    cg.remember_names({key: vids[i][0]})
                    state["vram_totals"].setdefault(key, vids[i][1])
                else:
                    rejected.add(key)   # software/mirror adapter — not a GPU

    extra = []
    for key in sorted(cg.seen_luids):
        if key in state["nvml_luids"] or key in rejected:
            continue
        if not cg.has_name(key):
            continue            # WMI naming still pending — show it next tick
        d = cg_data.get(key)
        if d is not None:
            extra.append({"name": cg.name_for(key),
                          "pct": d["util"] / 100.0,
                          "vram_used": d["vram_used"],
                          "vram_total": state["vram_totals"].get(key),
                          "cap": None, "rx": None, "tx": None, "pwr": None})
        else:
            # seen before, idle now — keep the row stable, report idle
            extra.append({"name": cg.name_for(key), "pct": 0.0,
                          "vram_used": 0.0,
                          "vram_total": state["vram_totals"].get(key),
                          "cap": None, "rx": None, "tx": None, "pwr": None})
    return extra