"""The Mac's own health for Tony's /status: CPU, GPU, memory, battery, temperatures, fans and storage.

Everything is read without sudo: psutil for CPU, memory and disks; `ioreg` for the GPU and the battery; `pmset` for
the power source; the SMC (IOKit, the same calls as the open-source smcFanControl) for the fans; the HID temperature
sensors (IOKit's event system, as macmon and Stats read them) for the chip, SSD and battery temperatures. A reading
the Mac does not offer (a desktop has no battery, an Intel Mac other sensors) is left out, never guessed.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import re
import shutil
import struct
import subprocess
from pathlib import Path
from typing import Any

import psutil

DATA_VOLUME = "/System/Volumes/Data"  # where user data lives on modern macOS ("/" is the read-only system volume)
CHIP_LIMIT_C = 105  # Apple silicon throttles near here; the % shown for the chip is of this ceiling
GB = 1024 ** 3


def _run(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def pct(value: float, total: float) -> float:
    return round(100 * value / total, 1) if total else 0.0


def cpu() -> dict[str, Any]:
    """Busy share of all cores, and how many cores' worth that is."""
    cores = psutil.cpu_count() or 1
    busy = psutil.cpu_percent(interval=0.5)
    perf = _run(["sysctl", "-n", "hw.perflevel0.logicalcpu", "hw.perflevel1.logicalcpu"]).split()
    out: dict[str, Any] = {"percent": round(busy, 1), "cores": cores, "busy_cores": round(busy * cores / 100, 1)}
    load = psutil.getloadavg()
    out["load"] = [round(x, 1) for x in load]
    if len(perf) == 2:
        out["split"] = [int(perf[0]), int(perf[1])]  # top-tier cores, then the rest
    return out


def gpu(text: str | None = None) -> dict[str, Any] | None:
    """GPU busy share, its cores, and the unified memory it holds now."""
    text = text if text is not None else _run(["ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOAccelerator"])
    util = re.search(r'"Device Utilization %"\s*=\s*(\d+)', text)
    if not util:
        return None
    cores = re.search(r'"gpu-core-count"\s*=\s*(\d+)', text)
    used = re.search(r'"In use system memory"\s*=\s*(\d+)', text)
    out: dict[str, Any] = {"percent": int(util.group(1))}
    if cores:
        out["cores"] = int(cores.group(1))
        out["busy_cores"] = round(out["percent"] * out["cores"] / 100, 1)
    if used:
        out["memory_gb"] = round(int(used.group(1)) / GB, 1)
    return out


def memory() -> dict[str, Any]:
    """Used memory as Activity Monitor counts it (app + wired + compressed), and swap."""
    vm = psutil.virtual_memory()
    used = vm.total - vm.available
    swap = psutil.swap_memory()
    return {"used_gb": round(used / GB, 1), "total_gb": round(vm.total / GB, 1), "percent": pct(used, vm.total),
            "swap_used_gb": round(swap.used / GB, 1), "swap_total_gb": round(swap.total / GB, 1)}


def battery(ioreg: str | None = None, pmset: str | None = None) -> dict[str, Any] | None:
    """Charge (as the menu bar shows it, and in mAh), health against the design capacity, and the power source."""
    ioreg = ioreg if ioreg is not None else _run(["ioreg", "-r", "-w", "0", "-c", "AppleSmartBattery"])
    pmset = pmset if pmset is not None else _run(["pmset", "-g", "batt"])

    def num(key: str) -> int | None:
        m = re.search(rf'"{key}"\s*=\s*(\d+)', ioreg)
        return int(m.group(1)) if m else None

    shown = re.search(r"(\d+)%;\s*([^;]+);\s*([^;\n]*)", pmset)
    if not shown:
        return None
    # "80%; AC attached; not charging present: true" or "64%; discharging; 5:12 remaining present: true"
    detail = re.sub(r"\s*(\(no estimate\)|\d+:\d\d remaining|present:.*)", "", shown.group(3)).strip()
    state = ", ".join(x for x in (shown.group(2).strip(), detail) if x)
    out: dict[str, Any] = {"percent": int(shown.group(1)), "state": state,
                           "source": "AC" if "AC Power" in pmset else "battery"}
    now, full, design = num("AppleRawCurrentCapacity"), num("AppleRawMaxCapacity"), num("DesignCapacity")
    if now and full:
        out["mah"], out["full_mah"] = now, full
    if full and design:
        out["design_mah"], out["health_percent"] = design, pct(full, design)
    cycles = num("CycleCount")
    if cycles is not None:
        out["cycles"] = cycles
    left = re.search(r"(\d+:\d\d) remaining", pmset)
    if left:
        out["remaining"] = left.group(1)
    return out


def storage() -> list[dict[str, Any]]:
    """The data volume and any other mounted disk, used of total."""
    out = []
    main = DATA_VOLUME if Path(DATA_VOLUME).exists() else "/"
    seen = set()
    for name, path in [("Mac", main), *((p.name, str(p)) for p in sorted(Path("/Volumes").glob("*")))]:
        try:
            usage = shutil.disk_usage(path)
        except OSError:
            continue
        if usage.total < GB or (usage.total, usage.used) in seen:  # the boot volume again, a recovery partition
            continue
        seen.add((usage.total, usage.used))
        out.append({"name": name, "used_gb": round(usage.used / GB), "total_gb": round(usage.total / GB),
                    "free_gb": round(usage.free / GB), "percent": pct(usage.used, usage.total)})
    return out


# ---- the SMC: fans ---------------------------------------------------------------------------------------------
class _Vers(ctypes.Structure):
    _fields_ = [("major", ctypes.c_uint8), ("minor", ctypes.c_uint8), ("build", ctypes.c_uint8),
                ("reserved", ctypes.c_uint8), ("release", ctypes.c_uint16)]


class _Limit(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint16), ("length", ctypes.c_uint16), ("cpu", ctypes.c_uint32),
                ("gpu", ctypes.c_uint32), ("mem", ctypes.c_uint32)]


class _KeyInfo(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("type", ctypes.c_uint32), ("attr", ctypes.c_uint8)]


class _Param(ctypes.Structure):
    _fields_ = [("key", ctypes.c_uint32), ("vers", _Vers), ("limit", _Limit), ("info", _KeyInfo),
                ("result", ctypes.c_uint8), ("status", ctypes.c_uint8), ("data8", ctypes.c_uint8),
                ("data32", ctypes.c_uint32), ("bytes", ctypes.c_uint8 * 32)]


_READ_INFO, _READ_BYTES, _SMC_CALL = 9, 5, 2


class SMC:
    """Read-only access to the System Management Controller (no sudo needed to read)."""

    def __init__(self) -> None:
        self.iokit = ctypes.cdll.LoadLibrary(ctypes.util.find_library("IOKit") or "IOKit")
        io = self.iokit
        io.IOServiceMatching.restype = ctypes.c_void_p
        io.IOServiceMatching.argtypes = [ctypes.c_char_p]
        io.IOServiceGetMatchingService.restype = ctypes.c_uint32
        io.IOServiceGetMatchingService.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        io.IOServiceOpen.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
                                     ctypes.POINTER(ctypes.c_uint32)]
        io.IOServiceClose.argtypes = [ctypes.c_uint32]
        io.IOObjectRelease.argtypes = [ctypes.c_uint32]
        io.IOConnectCallStructMethod.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_size_t,
                                                 ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t)]
        service = io.IOServiceGetMatchingService(0, io.IOServiceMatching(b"AppleSMC"))
        if not service:
            raise OSError("no AppleSMC service")
        task = ctypes.c_uint32.in_dll(ctypes.CDLL(None), "mach_task_self_")
        self.conn = ctypes.c_uint32()
        opened = io.IOServiceOpen(service, task.value, 0, ctypes.byref(self.conn))
        io.IOObjectRelease(service)
        if opened != 0:
            raise OSError(f"AppleSMC refused to open ({opened})")

    def close(self) -> None:
        self.iokit.IOServiceClose(self.conn.value)

    def _call(self, param: _Param) -> _Param | None:
        out = _Param()
        size = ctypes.c_size_t(ctypes.sizeof(_Param))
        code = self.iokit.IOConnectCallStructMethod(self.conn.value, _SMC_CALL, ctypes.byref(param),
                                                    ctypes.sizeof(_Param), ctypes.byref(out), ctypes.byref(size))
        return None if code or out.result else out

    def read(self, key: str) -> float | None:
        """A numeric key's value, or None when this Mac has no such key."""
        ask = _Param(key=int.from_bytes(key.encode(), "big"), data8=_READ_INFO)
        info = self._call(ask)
        if info is None:
            return None
        kind = info.info.type.to_bytes(4, "big").decode(errors="replace")
        got = self._call(_Param(key=ask.key, info=_KeyInfo(size=info.info.size), data8=_READ_BYTES))
        if got is None:
            return None
        raw = bytes(got.bytes[:info.info.size])
        if kind == "flt " and len(raw) == 4:
            return float(struct.unpack("<f", raw)[0])
        if kind in ("ui8 ", "ui16", "ui32"):
            return float(int.from_bytes(raw, "big"))
        if kind == "fpe2":
            return int.from_bytes(raw, "big") / 4
        return None


def fans() -> list[dict[str, Any]]:
    """Each fan's speed against its maximum (an empty list on a Mac without fans or an SMC)."""
    try:
        smc = SMC()
    except OSError:
        return []
    try:
        out = []
        for i in range(int(smc.read("FNum") or 0)):
            now, top = smc.read(f"F{i}Ac"), smc.read(f"F{i}Mx")
            if now is None or not top:
                continue
            out.append({"rpm": round(now), "max_rpm": round(top), "percent": pct(now, top)})
        return out
    finally:
        smc.close()


# ---- the HID temperature sensors -------------------------------------------------------------------------------
_TEMPERATURE_EVENT = 15
_UTF8 = 0x08000100


def sensor_readings() -> dict[str, list[float]]:
    """Every HID temperature sensor's name and readings in °C (Apple silicon: PMU tdie*, NAND, gas gauge)."""
    try:
        cf = ctypes.cdll.LoadLibrary(ctypes.util.find_library("CoreFoundation") or "CoreFoundation")
        io = ctypes.cdll.LoadLibrary(ctypes.util.find_library("IOKit") or "IOKit")
    except OSError:
        return {}
    ptr = ctypes.c_void_p
    cf.CFDictionaryCreate.restype = ptr
    cf.CFDictionaryCreate.argtypes = [ptr, ctypes.POINTER(ptr), ctypes.POINTER(ptr), ctypes.c_long, ptr, ptr]
    cf.CFNumberCreate.restype = ptr
    cf.CFNumberCreate.argtypes = [ptr, ctypes.c_int, ptr]
    cf.CFStringCreateWithCString.restype = ptr
    cf.CFStringCreateWithCString.argtypes = [ptr, ctypes.c_char_p, ctypes.c_uint32]
    cf.CFArrayGetCount.restype = ctypes.c_long
    cf.CFArrayGetCount.argtypes = [ptr]
    cf.CFArrayGetValueAtIndex.restype = ptr
    cf.CFArrayGetValueAtIndex.argtypes = [ptr, ctypes.c_long]
    cf.CFStringGetCString.argtypes = [ptr, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
    cf.CFRelease.argtypes = [ptr]
    try:
        io.IOHIDEventSystemClientCreate.restype = ptr
        io.IOHIDEventSystemClientCreate.argtypes = [ptr]
    except AttributeError:
        return {}
    io.IOHIDEventSystemClientSetMatching.argtypes = [ptr, ptr]
    io.IOHIDEventSystemClientCopyServices.restype = ptr
    io.IOHIDEventSystemClientCopyServices.argtypes = [ptr]
    io.IOHIDServiceClientCopyProperty.restype = ptr
    io.IOHIDServiceClientCopyProperty.argtypes = [ptr, ptr]
    io.IOHIDServiceClientCopyEvent.restype = ptr
    io.IOHIDServiceClientCopyEvent.argtypes = [ptr, ctypes.c_int64, ctypes.c_int32, ctypes.c_int64]
    io.IOHIDEventGetFloatValue.restype = ctypes.c_double
    io.IOHIDEventGetFloatValue.argtypes = [ptr, ctypes.c_int32]

    def text(s: str) -> Any:
        return cf.CFStringCreateWithCString(None, s.encode(), _UTF8)

    def number(n: int) -> Any:
        value = ctypes.c_int(n)
        return cf.CFNumberCreate(None, 9, ctypes.byref(value))  # kCFNumberIntType

    keys = (ptr * 2)(text("PrimaryUsagePage"), text("PrimaryUsage"))
    values = (ptr * 2)(number(0xFF00), number(5))  # Apple's vendor page, temperature sensors
    key_cb = ptr.in_dll(cf, "kCFTypeDictionaryKeyCallBacks")
    value_cb = ptr.in_dll(cf, "kCFTypeDictionaryValueCallBacks")
    matching = cf.CFDictionaryCreate(None, keys, values, 2, ctypes.addressof(key_cb), ctypes.addressof(value_cb))
    client = io.IOHIDEventSystemClientCreate(None)
    if not client:
        return {}
    io.IOHIDEventSystemClientSetMatching(client, matching)
    services = io.IOHIDEventSystemClientCopyServices(client)
    product = text("Product")
    out: dict[str, list[float]] = {}
    try:
        for i in range(cf.CFArrayGetCount(services) if services else 0):
            service = cf.CFArrayGetValueAtIndex(services, i)
            name = io.IOHIDServiceClientCopyProperty(service, product)
            buf = ctypes.create_string_buffer(128)
            if name:
                cf.CFStringGetCString(name, buf, 128, _UTF8)
                cf.CFRelease(name)
            event = io.IOHIDServiceClientCopyEvent(service, _TEMPERATURE_EVENT, 0, 0)
            if not event:
                continue
            value = io.IOHIDEventGetFloatValue(event, _TEMPERATURE_EVENT << 16)
            cf.CFRelease(event)
            if -40 < value < 150:  # some sensors report raw counts, not degrees
                out.setdefault(buf.value.decode(errors="replace") or "sensor", []).append(round(value, 1))
    finally:
        for obj in (services, client, matching, product, *keys, *values):
            if obj:
                cf.CFRelease(obj)
    return out


def temperatures(readings: dict[str, list[float]] | None = None) -> dict[str, Any]:
    """The chip (the hottest and the average of its die sensors), the SSD and the battery, in °C."""
    readings = sensor_readings() if readings is None else readings

    def group(match: str) -> list[float]:
        return [v for name, vals in readings.items() if re.search(match, name, re.IGNORECASE) for v in vals]

    out: dict[str, Any] = {}
    die = group(r"tdie|CPU|GPU|SOC")
    if die:
        hottest = max(die)
        out["chip"] = {"max_c": round(hottest), "avg_c": round(sum(die) / len(die)), "limit_c": CHIP_LIMIT_C,
                       "percent": pct(hottest, CHIP_LIMIT_C)}
    for key, match in (("ssd", r"NAND|SSD"), ("battery", r"battery|gas gauge")):
        vals = group(match)
        if vals:
            out[key] = {"c": round(max(vals))}
    return out


def sensors() -> dict[str, Any]:
    """Only the temperatures and fans (the Console's Overview polls these every few seconds)."""
    return {"temperature": temperatures(), "fans": fans()}


def snapshot() -> dict[str, Any]:
    """Everything /status shows about the machine; a part this Mac cannot report is None or empty."""
    mem = memory()
    chip = _run(["sysctl", "-n", "machdep.cpu.brand_string"]).strip()
    return {"chip": f"{chip}, {mem['total_gb']:.0f} GB" if chip else None, "cpu": cpu(), "gpu": gpu(),
            "memory": mem, "battery": battery(), "temperature": temperatures(), "fans": fans(), "storage": storage()}
