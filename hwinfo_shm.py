"""Read real sensor values from HWiNFO Shared Memory (SM2 format).
Author: maciej@gmx.net

HWiNFO (https://www.hwinfo.com) can publish ALL of its sensor readings into
a named file mapping — enable it in HWiNFO: sensor window -> Settings ->
"Shared Memory Support" (pick Global or Local scope). While HWiNFO runs with
that option on, this module opens the mapping and reads selected values.
Used for REAL CPU package power on any vendor (AMD/Intel), replacing the
estimate whenever HWiNFO is available.

Detection & degradation (never crash, never fake):
  * mapping missing        -> HWiNFO not running / option off  -> None
  * HWiNFO closed          -> the named section dies with its last handle;
                              re-opened by name every 5 s, so the estimate
                              takes over within ~5 s of closing HWiNFO -> None
  * stale poll (>90 s)     -> HWiNFO stopped publishing (closed, or the free
                              version's ~12 h session limit); stays degraded
                              until polling resumes             -> None
  * header fails sanity    -> format changed / corrupt          -> None
All reads return None in those cases and the monitor falls back to its
estimate, clearly marked "(est.)" in both GUIs. Detection is live: if
HWiNFO starts (or the option gets enabled) while the monitor is already
running, the mapping is re-opened automatically within ~10 s — no restart
needed.

Format (community-documented SM2 contract, little-endian):
  header (44 B):
    u32 signature, u32 version, u32 revision, i64 poll_time,
    u32 sensor_off,  u32 sensor_stride,  u32 sensor_count,
    u32 reading_off, u32 reading_stride, u32 reading_count
  sensor element (>= 264 B):
    u32 id, u32 instance, char name_orig[128], char name_user[128]
  reading element (>= 316 B):
    u32 type          (1 temp, 2 volt, 3 fan, 4 current, 5 power,
                       6 clock, 7 usage, 8+ other)
    u32 sensor_index, u32 id,
    char label_orig[128], char label_user[128], char unit[16],
    f64 value, f64 min, f64 max, f64 avg
  Strides come from the header — HWiNFO may append fields at the end.
"""
from __future__ import annotations

import ctypes
import struct
import sys
import time

_FILE_MAP_READ = 0x0002
_MAPPING_NAMES = (          # tried in order; Local covers non-admin sessions
    "Global\\HWiNFO_SENS_SM2",
    "Local\\HWiNFO_SENS_SM2",
)

_HEADER_FMT = "<IIIqIIIIII"       # 44 bytes: sig, ver, rev, poll,
                                  # 3x sensor, 3x reading section fields
_HEADER_SIZE = struct.calcsize(_HEADER_FMT)
_MIN_SENSOR_SIZE = 264
_MIN_READING_SIZE = 316
_VALUE_OFF = 284                  # f64 current value inside a reading element
_LABEL_ORIG_OFF = 12
_LABEL_USER_OFF = 140
_UNIT_OFF = 268
_MAX_READINGS = 8192              # sanity cap; HWiNFO has a few hundred
_STALE_S = 90.0                   # HWiNFO poll period is user-configurable
                                  # (1..60 s); frozen this long => not running
_OPEN_RETRY_S = 10.0              # re-try opening the mapping this often
                                  # (HWiNFO may start / enable Shared Memory
                                  #  after the monitor is already running)
_REOPEN_CHECK_S = 5.0             # how often to re-open the mapping to tell
                                  # "HWiNFO still runs" from "HWiNFO was
                                  # closed" (a held handle would otherwise
                                  # keep a frozen buffer readable forever)

# CPU package power, tried in order. Exact matches first, then substrings.
# (unit must be W for substring matches.)
_POWER_LABELS_EXACT = ("cpu package power", "cpu ptp", "cpu socket power",
                       "package power")
_POWER_LABELS_CONTAIN = ("package power", "cpu total power",
                         "core voltage regulator (cpu pwr)")


def _cstr(buf: bytes, off: int, length: int) -> str:
    raw = buf[off:off + length]
    z = raw.find(b"\x00")
    if z >= 0:
        raw = raw[:z]
    return raw.decode("utf-8", "replace").strip()


class HwInfoShm:
    """HWiNFO Shared Memory reader. cpu_power_w() -> float (watts) or None."""

    def __init__(self):
        self.ok = False
        self._h_map = None
        self._h_view = None
        self._name = None
        self._last_poll = 0
        self._last_change = 0.0
        self._last_open_attempt = 0.0
        self._last_reopen = time.monotonic()
        self._dead = False
        # True when the mapping EXISTS but our process may not open it
        # (HWiNFO runs elevated and creates an admin-only DACL) — the
        # GUIs use this to explain why CPU power stays an estimate.
        self.access_denied = False
        if sys.platform == "win32":
            self._open()

    # ------------------------------------------------------------ lifecycle

    def _open(self):
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenFileMappingW.restype = ctypes.c_void_p
            k32.OpenFileMappingW.argtypes = [ctypes.c_uint, ctypes.c_bool,
                                             ctypes.c_wchar_p]
            k32.MapViewOfFile.restype = ctypes.c_void_p
            k32.MapViewOfFile.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                          ctypes.c_ulong, ctypes.c_ulong,
                                          ctypes.c_size_t]
            self._k32 = k32
            denied = False
            for name in _MAPPING_NAMES:
                h = k32.OpenFileMappingW(_FILE_MAP_READ, False, name)
                if not h:
                    if ctypes.get_last_error() == 5:   # ERROR_ACCESS_DENIED
                        denied = True
                    continue
                view = k32.MapViewOfFile(h, _FILE_MAP_READ, 0, 0, 0)
                if not view:
                    k32.CloseHandle(h)
                    continue
                self._h_map, self._h_view, self._name = h, view, name
                self.ok = True
                self.access_denied = False
                self._last_change = time.monotonic()
                return
            # nothing opened: only claim "denied" if some probe actually
            # hit ERROR_ACCESS_DENIED (a plain "not found" is not denial)
            self.access_denied = denied
        except Exception:
            self.ok = False

    def close(self):
        if self._h_view and self._k32:
            try:
                self._k32.UnmapViewOfFile(ctypes.c_void_p(self._h_view))
            except Exception:
                pass
        if self._h_map and self._k32:
            try:
                self._k32.CloseHandle(ctypes.c_void_p(self._h_map))
            except Exception:
                pass
        self._h_view = self._h_map = None
        self.ok = False

    # ----------------------------------------------------------------- read

    def _reopen_check(self):
        """Detect that HWiNFO was closed while the monitor keeps running.

        The named section object outlives HWiNFO as long as any handle stays
        open — ours would keep a frozen buffer readable forever. So every
        _REOPEN_CHECK_S we drop our handles and re-open by name: HWiNFO
        alive -> re-open succeeds, nothing changes; HWiNFO closed -> the
        section is gone and ok goes False (the estimate takes over within
        seconds). _last_poll/_last_change are NOT touched: a restarted
        HWiNFO has a new poll value and _snapshot() recovers on its own.
        """
        k32 = getattr(self, "_k32", None)
        if k32 is None or not self.ok:
            return
        try:
            if self._h_view:
                k32.UnmapViewOfFile(ctypes.c_void_p(self._h_view))
            if self._h_map:
                k32.CloseHandle(ctypes.c_void_p(self._h_map))
        except Exception:
            pass
        self._h_view = self._h_map = None
        self.ok = False
        try:
            h = k32.OpenFileMappingW(_FILE_MAP_READ, False, self._name)
        except Exception:
            h = None
        if not h:
            # gone -> ok stays False; error 5 means "exists but not for us"
            self.access_denied = ctypes.get_last_error() == 5
            return
        view = k32.MapViewOfFile(h, _FILE_MAP_READ, 0, 0, 0)
        if not view:
            k32.CloseHandle(h)
            return
        self._h_map, self._h_view = h, view
        self.ok = True
        self.access_denied = False

    def _snapshot(self) -> bytes | None:
        """Header + full payload as one bytes blob, or None if unusable."""
        if not self.ok or self._dead:
            return None
        try:
            head = ctypes.string_at(ctypes.c_void_p(self._h_view),
                                    _HEADER_SIZE)
            (sig, ver, rev, poll, s_off, s_stride, s_cnt,
             r_off, r_stride, r_cnt) = struct.unpack(_HEADER_FMT, head)
            if ver != 2 or r_cnt == 0 or r_cnt > _MAX_READINGS:
                self._dead = True
                return None
            if r_stride < _MIN_READING_SIZE or s_stride < _MIN_SENSOR_SIZE:
                self._dead = True
                return None
            total = r_off + r_stride * r_cnt
            if total > 64 * 1024 * 1024:      # 64 MiB sanity ceiling
                self._dead = True
                return None
            now = time.monotonic()
            if poll != self._last_poll:
                self._last_poll = poll
                self._last_change = now
                self._dead = False        # HWiNFO (re)started -> recover
            elif now - self._last_change > _STALE_S:
                # HWiNFO stopped updating (closed, or free-version 12 h
                # limit). Stay degraded until polling resumes — do NOT
                # refresh _last_change here, or the frozen buffer would be
                # served again for the next _STALE_S seconds.
                return None
            return ctypes.string_at(ctypes.c_void_p(self._h_view), total)
        except Exception:
            self._dead = True
            return None

    def _find_power(self, buf: bytes, r_off: int, r_stride: int,
                    r_cnt: int) -> float | None:
        best = None
        best_prio = 99
        for i in range(r_cnt):
            base = r_off + i * r_stride
            rtype, _sidx, _rid = struct.unpack_from("<III", buf, base)
            label = _cstr(buf, base + _LABEL_ORIG_OFF, 128).lower()
            if not label:
                label = _cstr(buf, base + _LABEL_USER_OFF, 128).lower()
            unit = _cstr(buf, base + _UNIT_OFF, 16).lower()
            prio = None
            for p, cand in enumerate(_POWER_LABELS_EXACT):
                if label == cand:
                    prio = p
                    break
            if prio is None and unit == "w":
                for p, cand in enumerate(_POWER_LABELS_CONTAIN):
                    if cand in label:
                        prio = 10 + p
                        break
            if prio is None or (best is not None and prio >= best_prio):
                continue
            val = struct.unpack_from("<d", buf, base + _VALUE_OFF)[0]
            if 1.0 < val < 1000.0:            # plausible CPU package watts
                best, best_prio = val, prio
        return best

    def cpu_power_w(self) -> float | None:
        """Real CPU package power in watts, or None (degrade to estimate)."""
        now = time.monotonic()
        # HWiNFO (or its Shared Memory option) may appear AFTER we started:
        # re-try opening the mapping every _OPEN_RETRY_S instead of giving
        # up at construction time.
        if not self.ok and not self._dead:
            if now - self._last_open_attempt >= _OPEN_RETRY_S:
                self._last_open_attempt = now
                self._open()
            if not self.ok:
                return None
        # ... and may disappear again: re-open by name every _REOPEN_CHECK_S
        # to tell "HWiNFO closed" from "frozen buffer we still hold open".
        if now - self._last_reopen >= _REOPEN_CHECK_S:
            self._last_reopen = now
            self._reopen_check()
        buf = self._snapshot()
        if buf is None:
            return None
        try:
            (_sig, _ver, _rev, _poll, _so, _ss, _sc,
             r_off, r_stride, r_cnt) = struct.unpack(_HEADER_FMT,
                                                     buf[:_HEADER_SIZE])
            return self._find_power(buf, r_off, r_stride, r_cnt)
        except Exception:
            self._dead = True
            return None