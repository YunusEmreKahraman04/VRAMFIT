"""Hardware discovery and live memory/thermal sampling (AMD/Intel/NVIDIA on Linux & Windows, Apple Silicon)."""

from __future__ import annotations

import ctypes
import logging
import os
import platform
import re
import shutil
import subprocess
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from . import DEFAULT_SAMPLE_INTERVAL_SEC, GIB, MIB

logger = logging.getLogger(__name__)


def subprocess_no_window_kwargs() -> dict[str, Any]:
    """Return Windows CREATE_NO_WINDOW creationflags so GUI apps never flash cmd.exe."""
    if platform.system() == "Windows":
        flag = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if flag:
            return {"creationflags": flag}
    return {}


@dataclass
class GpuSnapshot:
    vram_total: int
    vram_used: int
    gtt_total: int | None = None
    gtt_used: int | None = None
    gpu_util_pct: float | None = None
    temp_c: float | None = None
    power_w: float | None = None


@dataclass
class GpuDevice:
    id: str
    vendor: str  # "amd" | "nvidia" | "intel" | "apple" | "gpu"
    name: str
    vram_total: int
    sysfs_path: Path | None = None
    nvidia_index: int | None = None
    windows_luid: str | None = None
    windows_shared_total: int | None = None
    windows_unified: bool = False

    def read(self) -> GpuSnapshot | None:
        if self.vendor == "amd" and self.sysfs_path is not None:
            return read_amd_sysfs_dir(self.sysfs_path)
        if self.vendor == "nvidia" and self.nvidia_index is not None:
            return _read_nvidia_smi_index(self.nvidia_index)
        if self.windows_luid is not None:
            return _read_windows_pdh_gpu(
                self.windows_luid,
                self.vram_total,
                self.windows_shared_total,
                unified=self.windows_unified,
            )
        if self.vendor == "apple":
            ram = read_ram_snapshot()
            if ram is not None:
                return GpuSnapshot(vram_total=ram.total, vram_used=ram.used)
        return None


@dataclass
class RamSnapshot:
    total: int
    used: int
    available: int


@dataclass
class VramProcess:
    pid: int
    name: str
    vram_bytes: int
    source: str = "drm"  # "drm" | "nvidia" | "ollama"


@dataclass
class MemoryPeak:
    start_vram: int | None = None
    peak_vram: int | None = None
    end_vram: int | None = None
    start_gtt: int | None = None
    peak_gtt: int | None = None
    start_ram: int | None = None
    peak_ram: int | None = None
    peak_temp_c: float | None = None
    peak_power_w: float | None = None
    samples: int = 0


def read_ram_snapshot() -> RamSnapshot | None:
    system = platform.system()
    if system == "Linux":
        try:
            info: dict[str, int] = {}
            with open("/proc/meminfo", "r", encoding="utf-8") as fh:
                for line in fh:
                    parts = line.split(":")
                    if len(parts) != 2:
                        continue
                    key = parts[0].strip()
                    val_parts = parts[1].strip().split()
                    if val_parts and val_parts[0].isdigit():
                        info[key] = int(val_parts[0]) * 1024
            total = info.get("MemTotal", 0)
            avail = info.get("MemAvailable")
            if avail is None:
                avail = info.get("MemFree", 0) + info.get("Buffers", 0) + info.get("Cached", 0)
            if total > 0:
                return RamSnapshot(total=total, used=max(0, total - avail), available=avail)
        except OSError as exc:
            logger.debug("Failed reading /proc/meminfo: %s", exc)
            return None

    if system == "Windows":
        try:
            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
                total = int(stat.ullTotalPhys)
                avail = int(stat.ullAvailPhys)
                return RamSnapshot(total=total, used=max(0, total - avail), available=avail)
        except (OSError, AttributeError) as exc:
            logger.debug("Failed reading Windows memory status: %s", exc)
            return None

    if system == "Darwin":
        try:
            total_s = subprocess.run(
                ["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=3, check=False
            ).stdout.strip()
            total = int(total_s)
            vm_out = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=3, check=False).stdout
            ps_m = re.search(r"page size of (\d+) bytes", vm_out)
            page_size = int(ps_m.group(1)) if ps_m else 16384
            pages: dict[str, int] = {}
            for line in vm_out.splitlines():
                m = re.match(r"^([^:]+):\s+(\d+)", line.strip())
                if m:
                    pages[m.group(1).strip().lower()] = int(m.group(2))
            free_p = (
                pages.get("pages free", 0)
                + pages.get("pages speculative", 0)
                + pages.get("pages purgeable", 0)
                + pages.get("pages inactive", 0)
            )
            avail = min(total, free_p * page_size)
            return RamSnapshot(total=total, used=max(0, total - avail), available=avail)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            logger.debug("Failed reading macOS memory stats: %s", exc)
            return None

    return None


def _read_int_file(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _read_amd_hwmon_metrics(device_dir: Path) -> tuple[float | None, float | None]:
    hwmon_root = device_dir / "hwmon"
    if not hwmon_root.exists():
        return None, None
    temp_c: float | None = None
    power_w: float | None = None
    try:
        for hw in sorted(hwmon_root.glob("hwmon*")):
            t_raw = _read_int_file(hw / "temp1_input")
            if t_raw is None:
                t_raw = _read_int_file(hw / "temp2_input")
            if t_raw is not None and t_raw > 0:
                temp_c = round(t_raw / 1000.0, 1)

            p_raw = _read_int_file(hw / "power1_average")
            if p_raw is None:
                p_raw = _read_int_file(hw / "power1_input")
            if p_raw is not None and p_raw >= 0:
                power_w = round(p_raw / 1_000_000.0, 1)
            if temp_c is not None or power_w is not None:
                break
    except OSError as exc:
        logger.debug("Failed reading AMD hwmon under %s: %s", hwmon_root, exc)
    return temp_c, power_w


def read_amd_sysfs_dir(device_dir: Path) -> GpuSnapshot | None:
    """Read AMD VRAM, GTT, utilization, temperature, and power from a DRM sysfs device dir."""
    total = _read_int_file(device_dir / "mem_info_vram_total")
    used = _read_int_file(device_dir / "mem_info_vram_used")
    if total is None or used is None or total <= 0:
        return None
    gtt_total = _read_int_file(device_dir / "mem_info_gtt_total")
    gtt_used = _read_int_file(device_dir / "mem_info_gtt_used")
    busy = _read_int_file(device_dir / "gpu_busy_percent")
    temp_c, power_w = _read_amd_hwmon_metrics(device_dir)
    return GpuSnapshot(
        vram_total=total,
        vram_used=used,
        gtt_total=gtt_total,
        gtt_used=gtt_used,
        gpu_util_pct=float(busy) if busy is not None else None,
        temp_c=temp_c,
        power_w=power_w,
    )


def _resolve_amd_name(card_name: str, device_dir: Path) -> str:
    slot = None
    try:
        for line in (device_dir / "uevent").read_text(encoding="utf-8").splitlines():
            if line.startswith("PCI_SLOT_NAME="):
                slot = line.split("=", 1)[1].strip()
                break
    except OSError:
        pass

    if slot and shutil.which("lspci"):
        try:
            proc = subprocess.run(["lspci", "-s", slot], capture_output=True, text=True, timeout=3, check=False)
            out = proc.stdout.strip()
            if out:
                desc = out.split(": ", 1)[1] if ": " in out else out
                desc = re.sub(r"\s*\(rev [^)]+\)\s*$", "", desc)
                desc = desc.replace("Advanced Micro Devices, Inc. [AMD/ATI] ", "AMD ")
                return desc.strip()
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("lspci failed for slot %s: %s", slot, exc)
    return f"AMD GPU ({card_name})"


def _discover_amd_gpus() -> list[GpuDevice]:
    gpus: list[GpuDevice] = []
    drm_root = Path("/sys/class/drm")
    if not drm_root.exists():
        return gpus

    cards = sorted(
        [p for p in drm_root.iterdir() if re.fullmatch(r"card\d+", p.name)],
        key=lambda p: int(p.name[4:]),
    )
    for card in cards:
        dev = card / "device"
        snap = read_amd_sysfs_dir(dev)
        if snap is None:
            continue
        gpus.append(
            GpuDevice(
                id=f"amd:{card.name}",
                vendor="amd",
                name=_resolve_amd_name(card.name, dev),
                vram_total=snap.vram_total,
                sysfs_path=dev,
            )
        )
    return gpus


def _parse_optional_float(val: str) -> float | None:
    s = val.strip()
    if not s or s.upper() in ("N/A", "[N/A]", "[NOT SUPPORTED]"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def parse_nvidia_smi_csv_line(line: str) -> GpuSnapshot | None:
    """Parse a single CSV line from `nvidia-smi --query-gpu=memory.total,memory.used,utilization.gpu,temperature.gpu,power.draw`."""
    parts = [p.strip() for p in line.strip().split(",")]
    if len(parts) < 2:
        return None
    total_mib = _parse_optional_float(parts[0])
    used_mib = _parse_optional_float(parts[1])
    if total_mib is None or used_mib is None or total_mib <= 0:
        return None
    return GpuSnapshot(
        vram_total=int(total_mib * MIB),
        vram_used=int(used_mib * MIB),
        gpu_util_pct=_parse_optional_float(parts[2]) if len(parts) > 2 else None,
        temp_c=_parse_optional_float(parts[3]) if len(parts) > 3 else None,
        power_w=_parse_optional_float(parts[4]) if len(parts) > 4 else None,
    )


def _find_nvidia_smi() -> str | None:
    """Locate nvidia-smi across PATH, System32, NVSMI, and Windows DriverStore."""
    found = shutil.which("nvidia-smi")
    if found:
        return found
    if platform.system() == "Windows":
        sys_root = Path(os.environ.get("SystemRoot") or r"C:\Windows")
        prog_files = Path(os.environ.get("ProgramFiles") or r"C:\Program Files")
        for cand in (
            sys_root / "System32" / "nvidia-smi.exe",
            prog_files / "NVIDIA Corporation" / "NVSMI" / "nvidia-smi.exe",
        ):
            if cand.is_file():
                return str(cand)
        driver_store = sys_root / "System32" / "DriverStore" / "FileRepository"
        if driver_store.is_dir():
            try:
                for cand in sorted(driver_store.glob("nv*/nvidia-smi.exe"), reverse=True):
                    if cand.is_file():
                        return str(cand)
            except OSError:
                pass
    return None


def _discover_nvidia_gpus() -> list[GpuDevice]:
    gpus: list[GpuDevice] = []
    smi = _find_nvidia_smi()
    if not smi:
        return gpus
    try:
        proc = subprocess.run(
            [smi, "--query-gpu=index,name,memory.total,memory.used", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
            **subprocess_no_window_kwargs(),
        )
        if proc.returncode != 0:
            return gpus
        for line in proc.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 4:
                continue
            idx = int(parts[0])
            total_mib = _parse_optional_float(parts[2])
            if total_mib is None or total_mib <= 0:
                continue
            gpus.append(
                GpuDevice(
                    id=f"nvidia:{idx}",
                    vendor="nvidia",
                    name=parts[1],
                    vram_total=int(total_mib * MIB),
                    nvidia_index=idx,
                )
            )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        logger.debug("nvidia-smi discovery failed: %s", exc)
        return gpus
    return gpus


def _read_nvidia_smi_index(index: int) -> GpuSnapshot | None:
    smi = _find_nvidia_smi()
    if not smi:
        return None
    try:
        proc = subprocess.run(
            [
                smi,
                "-i",
                str(index),
                "--query-gpu=memory.total,memory.used,utilization.gpu,temperature.gpu,power.draw",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
            **subprocess_no_window_kwargs(),
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        return parse_nvidia_smi_csv_line(proc.stdout.strip().splitlines()[0])
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        logger.debug("nvidia-smi read failed for index %d: %s", index, exc)
        return None


def vendor_from_pci_id(vendor_id: int) -> str:
    """Map PCI vendor ID to normalized vramfit vendor string."""
    if vendor_id in (0x1002, 0x1022):
        return "amd"
    if vendor_id == 0x10DE:
        return "nvidia"
    if vendor_id == 0x8086:
        return "intel"
    return "gpu"


def format_luid_tag(high_part: int, low_part: int) -> str:
    """Format a Windows LUID into the canonical PDH GPU instance substring."""
    return f"luid_0x{high_part & 0xFFFFFFFF:08x}_0x{low_part & 0xFFFFFFFF:08x}"


_LUID_RE = re.compile(r"luid_0x([0-9a-fA-F]+)_0x([0-9a-fA-F]+)")
_PID_RE = re.compile(r"(?:^|_)pid_(\d+)(?:_|$)", re.IGNORECASE)
_ENGINE_RE = re.compile(r"(phys_\d+_eng_\d+_engtype_.+)$", re.IGNORECASE)


def _parse_luid_tuple(text: str) -> tuple[int, int] | None:
    m = _LUID_RE.search(text)
    if not m:
        return None
    try:
        return int(m.group(1), 16), int(m.group(2), 16)
    except ValueError:
        return None


def parse_windows_pdh_gpu_snapshot(
    luid_tag: str,
    vram_total: int,
    shared_total: int | None,
    dedicated_items: list[tuple[str, float]],
    shared_items: list[tuple[str, float]],
    engine_items: list[tuple[str, float]],
    unified: bool = False,
) -> GpuSnapshot | None:
    """Aggregate Windows PDH GPU counter samples for one DXGI adapter LUID."""
    target_luid = _parse_luid_tuple(luid_tag)
    if target_luid is None or vram_total <= 0:
        return None

    ded_sum = 0
    ded_matched = False
    for name, val in dedicated_items:
        if _parse_luid_tuple(name) == target_luid:
            ded_matched = True
            if val > 0:
                ded_sum += int(val)

    shared_sum = 0
    shared_matched = False
    for name, val in shared_items:
        if _parse_luid_tuple(name) == target_luid:
            shared_matched = True
            if val > 0:
                shared_sum += int(val)

    # If PDH returned GPU memory instances for other adapters but this adapter is idle/sleeping, report 0 used
    if not ded_matched and not shared_matched and not dedicated_items and not shared_items:
        return None

    engine_totals: dict[str, float] = {}
    for name, val in engine_items:
        if _parse_luid_tuple(name) != target_luid:
            continue
        if val < 0:
            continue
        em = _ENGINE_RE.search(name)
        eng_key = em.group(1).lower() if em else "default"
        engine_totals[eng_key] = engine_totals.get(eng_key, 0.0) + float(val)

    util_pct: float | None = None
    if engine_totals:
        util_pct = round(min(100.0, max(0.0, max(engine_totals.values()))), 1)

    if unified:
        return GpuSnapshot(
            vram_total=vram_total,
            vram_used=max(0, ded_sum + shared_sum),
            gtt_total=None,
            gtt_used=None,
            gpu_util_pct=util_pct,
        )

    return GpuSnapshot(
        vram_total=vram_total,
        vram_used=max(0, ded_sum),
        gtt_total=shared_total if (shared_total and shared_total > 0) else None,
        gtt_used=max(0, shared_sum) if (shared_matched or shared_items) else None,
        gpu_util_pct=util_pct,
    )


def parse_windows_pdh_gpu_processes(
    items: list[tuple[str, float]],
    luid_tag: str | None = None,
    name_resolver: Callable[[int], str] | None = None,
    limit: int = 5,
) -> list[VramProcess]:
    """Aggregate Windows PDH `\\GPU Process Memory(*)\\Dedicated Usage` items by PID."""
    target_luid = _parse_luid_tuple(luid_tag) if luid_tag else None
    by_pid: dict[int, int] = {}
    for name, val in items:
        if val <= 0:
            continue
        if target_luid is not None and _parse_luid_tuple(name) != target_luid:
            continue
        pm = _PID_RE.search(name)
        if not pm:
            continue
        pid = int(pm.group(1))
        if pid <= 0:
            continue
        by_pid[pid] = by_pid.get(pid, 0) + int(val)

    resolver = name_resolver or (lambda pid: f"pid:{pid}")
    procs: list[VramProcess] = []
    for pid, vram_b in sorted(by_pid.items(), key=lambda kv: kv[1], reverse=True)[: max(limit, 1)]:
        procs.append(VramProcess(pid=pid, name=resolver(pid), vram_bytes=vram_b, source="pdh"))
    return procs


class _PDH_FMT_VALUE_UNION(ctypes.Union):
    _fields_ = [
        ("longValue", ctypes.c_long),
        ("doubleValue", ctypes.c_double),
        ("largeValue", ctypes.c_longlong),
    ]


class _PDH_FMT_COUNTERVALUE(ctypes.Structure):
    _fields_ = [
        ("CStatus", ctypes.c_uint32),
        ("Value", _PDH_FMT_VALUE_UNION),
    ]


class _PDH_FMT_COUNTERVALUE_ITEM_W(ctypes.Structure):
    _fields_ = [
        ("szName", ctypes.c_wchar_p),
        ("FmtValue", _PDH_FMT_COUNTERVALUE),
    ]


_PDH_FMT_DOUBLE = 0x00000200
_PDH_FMT_LARGE = 0x00000400
_PDH_MORE_DATA = 0x800007D2
_PDH_VALID_STATUSES = (0, 1)  # PDH_CSTATUS_VALID_DATA, PDH_CSTATUS_NEW_DATA


def _load_windows_pdh() -> Any | None:
    if platform.system() != "Windows":
        return None
    try:
        pdh = ctypes.WinDLL("pdh")  # type: ignore[attr-defined]
        pdh.PdhOpenQueryW.argtypes = [ctypes.c_wchar_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_void_p)]
        pdh.PdhOpenQueryW.restype = ctypes.c_uint32
        pdh.PdhAddEnglishCounterW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        pdh.PdhAddEnglishCounterW.restype = ctypes.c_uint32
        pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
        pdh.PdhCollectQueryData.restype = ctypes.c_uint32
        pdh.PdhGetFormattedCounterArrayW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.c_void_p,
        ]
        pdh.PdhGetFormattedCounterArrayW.restype = ctypes.c_uint32
        pdh.PdhCloseQuery.argtypes = [ctypes.c_void_p]
        pdh.PdhCloseQuery.restype = ctypes.c_uint32
        return pdh
    except (OSError, AttributeError) as exc:
        logger.debug("Unable to load Windows pdh.dll: %s", exc)
        return None


def _read_pdh_counter_array(pdh: Any, counter_handle: ctypes.c_void_p, fmt: int) -> list[tuple[str, float]]:
    if not counter_handle.value:
        return []
    buf_size = ctypes.c_uint32(0)
    item_count = ctypes.c_uint32(0)
    status = pdh.PdhGetFormattedCounterArrayW(
        counter_handle, fmt, ctypes.byref(buf_size), ctypes.byref(item_count), None
    )
    if status != _PDH_MORE_DATA or buf_size.value == 0:
        return []

    for _ in range(2):
        buf = ctypes.create_string_buffer(buf_size.value)
        status = pdh.PdhGetFormattedCounterArrayW(
            counter_handle, fmt, ctypes.byref(buf_size), ctypes.byref(item_count), buf
        )
        if status == 0:
            items_ptr = ctypes.cast(buf, ctypes.POINTER(_PDH_FMT_COUNTERVALUE_ITEM_W))
            out: list[tuple[str, float]] = []
            for i in range(item_count.value):
                item = items_ptr[i]
                if item.szName and item.FmtValue.CStatus in _PDH_VALID_STATUSES:
                    val = (
                        float(item.FmtValue.Value.largeValue)
                        if fmt == _PDH_FMT_LARGE
                        else float(item.FmtValue.Value.doubleValue)
                    )
                    out.append((item.szName, val))
            return out
        if status != _PDH_MORE_DATA or buf_size.value == 0:
            return []
    return []


class _WindowsPdhGpuReader:
    """Thread-safe persistent Windows PDH query for GPU Dedicated/Shared VRAM & Engine Utilization."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pdh: Any | None = _load_windows_pdh()
        self._query = ctypes.c_void_p()
        self._c_ded = ctypes.c_void_p()
        self._c_shared = ctypes.c_void_p()
        self._c_engine = ctypes.c_void_p()
        self._initialized = False
        self._available = False

    def _close_unlocked(self) -> None:
        if self._pdh is not None and self._query.value:
            try:
                self._pdh.PdhCloseQuery(self._query)
            except OSError:
                pass
        self._query = ctypes.c_void_p()
        self._c_ded = ctypes.c_void_p()
        self._c_shared = ctypes.c_void_p()
        self._c_engine = ctypes.c_void_p()
        self._available = False

    def _open_unlocked(self) -> bool:
        self._initialized = True
        if self._pdh is None:
            return False
        self._close_unlocked()
        q = ctypes.c_void_p()
        if self._pdh.PdhOpenQueryW(None, 0, ctypes.byref(q)) != 0 or not q.value:
            return False
        self._query = q
        c_ded = ctypes.c_void_p()
        c_shared = ctypes.c_void_p()
        c_eng = ctypes.c_void_p()
        ok_ded = self._pdh.PdhAddEnglishCounterW(
            q, r"\GPU Adapter Memory(*)\Dedicated Usage", 0, ctypes.byref(c_ded)
        ) == 0
        ok_shared = self._pdh.PdhAddEnglishCounterW(
            q, r"\GPU Adapter Memory(*)\Shared Usage", 0, ctypes.byref(c_shared)
        ) == 0
        ok_eng = self._pdh.PdhAddEnglishCounterW(
            q, r"\GPU Engine(*)\Utilization Percentage", 0, ctypes.byref(c_eng)
        ) == 0
        if not ok_ded and not ok_shared:
            self._close_unlocked()
            return False
        if ok_ded:
            self._c_ded = c_ded
        if ok_shared:
            self._c_shared = c_shared
        if ok_eng:
            self._c_engine = c_eng
        # Prime the query so rate-based engine utilization has a baseline on the next read
        self._pdh.PdhCollectQueryData(q)
        self._available = True
        return True

    def read_adapter(
        self, luid_tag: str, vram_total: int, shared_total: int | None, unified: bool = False
    ) -> GpuSnapshot | None:
        with self._lock:
            if not self._available and not self._open_unlocked():
                return None
            assert self._pdh is not None
            if self._pdh.PdhCollectQueryData(self._query) != 0:
                # Driver reset or sleep/wake: reopen once cleanly
                if not self._open_unlocked() or self._pdh.PdhCollectQueryData(self._query) != 0:
                    return None
            ded_items = _read_pdh_counter_array(self._pdh, self._c_ded, _PDH_FMT_LARGE)
            shared_items = _read_pdh_counter_array(self._pdh, self._c_shared, _PDH_FMT_LARGE)
            eng_items = _read_pdh_counter_array(self._pdh, self._c_engine, _PDH_FMT_DOUBLE)
        return parse_windows_pdh_gpu_snapshot(
            luid_tag=luid_tag,
            vram_total=vram_total,
            shared_total=shared_total,
            dedicated_items=ded_items,
            shared_items=shared_items,
            engine_items=eng_items,
            unified=unified,
        )


_WINDOWS_PDH_READER: _WindowsPdhGpuReader | None = None
_WINDOWS_PDH_INIT_LOCK = threading.Lock()


def _read_windows_pdh_gpu(
    luid_tag: str, vram_total: int, shared_total: int | None, unified: bool = False
) -> GpuSnapshot | None:
    global _WINDOWS_PDH_READER
    if platform.system() != "Windows":
        return None
    with _WINDOWS_PDH_INIT_LOCK:
        if _WINDOWS_PDH_READER is None:
            _WINDOWS_PDH_READER = _WindowsPdhGpuReader()
        reader = _WINDOWS_PDH_READER
    return reader.read_adapter(luid_tag, vram_total, shared_total, unified=unified)


def _resolve_windows_process_name(pid: int) -> str:
    if platform.system() != "Windows" or pid <= 0:
        return f"pid:{pid}"
    try:
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.QueryFullProcessImageNameW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_wchar_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        kernel32.QueryFullProcessImageNameW.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int

        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
        if not handle:
            return f"pid:{pid}"
        try:
            size = ctypes.c_uint32(512)
            buf = ctypes.create_unicode_buffer(size.value)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)) and buf.value:
                return Path(buf.value.replace("\\", "/")).name or f"pid:{pid}"
        finally:
            kernel32.CloseHandle(handle)
    except (OSError, AttributeError):
        pass
    return f"pid:{pid}"


def _list_windows_pdh_vram_processes(luid_tag: str | None = None, limit: int = 5) -> list[VramProcess]:
    pdh = _load_windows_pdh()
    if pdh is None:
        return []
    q = ctypes.c_void_p()
    if pdh.PdhOpenQueryW(None, 0, ctypes.byref(q)) != 0 or not q.value:
        return []
    try:
        c_proc = ctypes.c_void_p()
        if pdh.PdhAddEnglishCounterW(q, r"\GPU Process Memory(*)\Dedicated Usage", 0, ctypes.byref(c_proc)) != 0:
            return []
        if pdh.PdhCollectQueryData(q) != 0:
            return []
        items = _read_pdh_counter_array(pdh, c_proc, _PDH_FMT_LARGE)
        return parse_windows_pdh_gpu_processes(
            items,
            luid_tag=luid_tag,
            name_resolver=_resolve_windows_process_name,
            limit=limit,
        )
    except (OSError, AttributeError) as exc:
        logger.debug("Windows PDH process memory query failed: %s", exc)
        return []
    finally:
        try:
            pdh.PdhCloseQuery(q)
        except OSError:
            pass


def _discover_windows_dxgi_gpus(existing_nvidia: list[GpuDevice]) -> list[GpuDevice]:
    """Discover AMD, Intel, and fallback NVIDIA GPUs on Windows via DXGI + PDH (zero external deps)."""
    if platform.system() != "Windows":
        return []

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_uint32),
            ("Data2", ctypes.c_uint16),
            ("Data3", ctypes.c_uint16),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class _LUID(ctypes.Structure):
        _fields_ = [("LowPart", ctypes.c_uint32), ("HighPart", ctypes.c_int32)]

    class _DXGI_ADAPTER_DESC1(ctypes.Structure):
        _fields_ = [
            ("Description", ctypes.c_wchar * 128),
            ("VendorId", ctypes.c_uint32),
            ("DeviceId", ctypes.c_uint32),
            ("SubSysId", ctypes.c_uint32),
            ("Revision", ctypes.c_uint32),
            ("DedicatedVideoMemory", ctypes.c_size_t),
            ("DedicatedSystemMemory", ctypes.c_size_t),
            ("SharedSystemMemory", ctypes.c_size_t),
            ("AdapterLuid", _LUID),
            ("Flags", ctypes.c_uint32),
        ]

    DXGI_ADAPTER_FLAG_SOFTWARE = 0x2
    iid_factory1 = _GUID(
        0x770AAE78,
        0xF26F,
        0x4DBA,
        (ctypes.c_ubyte * 8)(0xA8, 0x29, 0x25, 0x3C, 0x83, 0xD1, 0xB3, 0x87),
    )

    gpus: list[GpuDevice] = []
    has_nvidia_smi = bool(existing_nvidia)
    vendor_counts: dict[str, int] = {}

    try:
        dxgi = ctypes.WinDLL("dxgi")  # type: ignore[attr-defined]
        dxgi.CreateDXGIFactory1.argtypes = [ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)]
        dxgi.CreateDXGIFactory1.restype = ctypes.c_long

        factory_ptr = ctypes.c_void_p()
        hr = dxgi.CreateDXGIFactory1(ctypes.byref(iid_factory1), ctypes.byref(factory_ptr))
        if hr != 0 or not factory_ptr.value:
            return []

        release_proto = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)  # type: ignore[attr-defined]
        enum_adapters1_proto = ctypes.WINFUNCTYPE(  # type: ignore[attr-defined]
            ctypes.c_long, ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)
        )
        get_desc1_proto = ctypes.WINFUNCTYPE(  # type: ignore[attr-defined]
            ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_DXGI_ADAPTER_DESC1)
        )

        f_vtable = ctypes.cast(factory_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        enum_adapters1 = enum_adapters1_proto(f_vtable[12])
        release_factory = release_proto(f_vtable[2])

        try:
            idx = 0
            while idx < 32:
                adapter_ptr = ctypes.c_void_p()
                ehr = enum_adapters1(factory_ptr, idx, ctypes.byref(adapter_ptr))
                idx += 1
                if ehr != 0 or not adapter_ptr.value:
                    break
                a_vtable = ctypes.cast(adapter_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
                get_desc1 = get_desc1_proto(a_vtable[10])
                release_adapter = release_proto(a_vtable[2])
                try:
                    desc = _DXGI_ADAPTER_DESC1()
                    if get_desc1(adapter_ptr, ctypes.byref(desc)) != 0:
                        continue
                    if desc.Flags & DXGI_ADAPTER_FLAG_SOFTWARE:
                        continue
                    ded_vram = int(desc.DedicatedVideoMemory)
                    shared_mem = int(desc.SharedSystemMemory)
                    is_unified = ded_vram == 0
                    vram_total = ded_vram if ded_vram > 0 else shared_mem
                    if vram_total <= 0:
                        continue
                    vendor = vendor_from_pci_id(int(desc.VendorId))
                    if vendor == "nvidia" and has_nvidia_smi:
                        continue
                    v_idx = vendor_counts.get(vendor, 0)
                    vendor_counts[vendor] = v_idx + 1
                    name = (desc.Description or "").strip() or f"{vendor.upper()} GPU {v_idx}"
                    luid_tag = format_luid_tag(int(desc.AdapterLuid.HighPart), int(desc.AdapterLuid.LowPart))
                    gpus.append(
                        GpuDevice(
                            id=f"{vendor}:{v_idx}",
                            vendor=vendor,
                            name=name,
                            vram_total=vram_total,
                            windows_luid=luid_tag,
                            windows_shared_total=shared_mem if shared_mem > 0 else None,
                            windows_unified=is_unified,
                        )
                    )
                finally:
                    release_adapter(adapter_ptr)
        finally:
            release_factory(factory_ptr)
    except (OSError, AttributeError, ValueError) as exc:
        logger.debug("Windows DXGI GPU discovery failed: %s", exc)
        return []
    return gpus


def _discover_apple_gpus() -> list[GpuDevice]:
    if platform.system() != "Darwin":
        return []
    ram = read_ram_snapshot()
    if ram is None:
        return []
    brand = "Apple Silicon (Unified Memory)"
    try:
        out = subprocess.run(
            ["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True, timeout=3, check=False
        ).stdout.strip()
        if out:
            brand = f"{out} (Unified Memory)"
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("sysctl cpu brand lookup failed: %s", exc)
    return [GpuDevice(id="apple:0", vendor="apple", name=brand, vram_total=ram.total)]


def discover_gpus() -> list[GpuDevice]:
    """Discover NVIDIA, AMD, Intel, and Apple Silicon GPUs, sorted discrete-first by VRAM descending."""
    nvidia_gpus = _discover_nvidia_gpus()
    gpus = nvidia_gpus + _discover_amd_gpus() + _discover_windows_dxgi_gpus(nvidia_gpus) + _discover_apple_gpus()
    gpus.sort(key=lambda g: (0 if g.windows_unified else 1, g.vram_total), reverse=True)
    return gpus


def select_gpu(gpus: list[GpuDevice], selector: str | None) -> GpuDevice | None:
    if not gpus:
        if selector:
            raise ValueError(f"--gpu '{selector}' requested, but no supported GPU devices were detected.")
        return None
    if not selector:
        return gpus[0]

    sel = selector.strip().lower()
    for g in gpus:
        if g.id.lower() == sel or (g.sysfs_path and g.sysfs_path.parent.name.lower() == sel):
            return g
    if sel.isdigit():
        idx = int(sel)
        if 0 <= idx < len(gpus):
            return gpus[idx]
    for g in gpus:
        if sel in g.name.lower() or sel in g.id.lower():
            return g
    raise ValueError(
        f"--gpu '{selector}' did not match any device. Available: "
        + ", ".join(f"{g.id} ({g.name})" for g in gpus)
    )


def auto_contexts_for_gpu(gpu: GpuDevice | None) -> list[int]:
    if gpu is None:
        return [4096, 8192, 16384, 32768]
    vram_gb = gpu.vram_total / GIB
    if vram_gb <= 8.5:
        return [2048, 4096, 8192, 16384]
    if vram_gb < 15.5:
        return [4096, 8192, 16384, 32768]
    return [4096, 8192, 16384, 32768, 65536]


def parse_drm_fdinfo_vram(text: str) -> tuple[str | None, int]:
    """Parse Linux DRM fdinfo text for (drm-client-id, vram_bytes)."""
    client_id: str | None = None
    vram_bytes = 0
    unit_mult = {"b": 1, "kib": 1024, "kb": 1024, "mib": MIB, "mb": MIB, "gib": GIB, "gb": GIB}
    for line in text.splitlines():
        if line.startswith("drm-client-id:"):
            client_id = line.split(":", 1)[1].strip() or None
        elif line.startswith("drm-memory-vram:"):
            parts = line.split(":", 1)[1].strip().split()
            if not parts:
                continue
            try:
                val = float(parts[0])
            except ValueError:
                continue
            unit = parts[1].lower() if len(parts) > 1 else "kib"
            vram_bytes = max(vram_bytes, int(val * unit_mult.get(unit, 1024)))
    return client_id, vram_bytes


def parse_nvidia_compute_apps(stdout: str) -> list[VramProcess]:
    """Parse `nvidia-smi --query-compute-apps=pid,process_name,used_gpu_memory --format=csv,noheader,nounits`."""
    by_pid: dict[int, VramProcess] = {}
    for raw in stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        used_mib = _parse_optional_float(parts[2])
        if used_mib is None or used_mib <= 0:
            continue
        raw_name = parts[1].replace("\\", "/")
        name = Path(raw_name).name or raw_name or f"pid:{pid}"
        vram_b = int(used_mib * MIB)
        if pid in by_pid:
            by_pid[pid].vram_bytes += vram_b
        else:
            by_pid[pid] = VramProcess(pid=pid, name=name, vram_bytes=vram_b, source="nvidia")
    return sorted(by_pid.values(), key=lambda p: p.vram_bytes, reverse=True)


def _list_linux_drm_vram_processes(limit: int = 5) -> list[VramProcess]:
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return []
    clients: dict[tuple[int, str], int] = {}
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return []

    for pdir in entries:
        if not pdir.name.isdigit():
            continue
        pid = int(pdir.name)
        fdinfo_dir = pdir / "fdinfo"
        try:
            fd_files = list(fdinfo_dir.iterdir())
        except OSError:
            continue
        for fdf in fd_files:
            try:
                text = fdf.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if "drm-memory-vram:" not in text:
                continue
            cid, vram_b = parse_drm_fdinfo_vram(text)
            if vram_b <= 0:
                continue
            key = (pid, cid if cid is not None else fdf.name)
            prev = clients.get(key, 0)
            if vram_b > prev:
                clients[key] = vram_b

    by_pid: dict[int, int] = {}
    for (pid, _cid), vram_b in clients.items():
        by_pid[pid] = by_pid.get(pid, 0) + vram_b

    procs: list[VramProcess] = []
    for pid, vram_b in sorted(by_pid.items(), key=lambda kv: kv[1], reverse=True)[: max(limit, 1)]:
        name = f"pid:{pid}"
        try:
            comm = (proc_root / str(pid) / "comm").read_text(encoding="utf-8", errors="ignore").strip()
            if comm:
                name = comm
        except OSError:
            pass
        procs.append(VramProcess(pid=pid, name=name, vram_bytes=vram_b, source="drm"))
    return procs


def _list_nvidia_vram_processes(gpu_index: int | None = None, limit: int = 5) -> list[VramProcess]:
    smi = _find_nvidia_smi()
    if not smi:
        return []
    cmd = [smi]
    if gpu_index is not None:
        cmd.extend(["-i", str(gpu_index)])
    cmd.extend(["--query-compute-apps=pid,process_name,used_gpu_memory", "--format=csv,noheader,nounits"])
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4,
            check=False,
            **subprocess_no_window_kwargs(),
        )
        if proc.returncode != 0:
            return []
        return parse_nvidia_compute_apps(proc.stdout)[: max(limit, 1)]
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("nvidia-smi compute-apps query failed: %s", exc)
        return []


def list_vram_processes(gpu: GpuDevice | None = None, limit: int = 5) -> list[VramProcess]:
    """Return top GPU VRAM-consuming processes with zero external dependencies."""
    if gpu is not None and gpu.windows_luid is not None:
        return _list_windows_pdh_vram_processes(gpu.windows_luid, limit=limit)
    if gpu is not None and gpu.vendor == "nvidia":
        procs = _list_nvidia_vram_processes(gpu.nvidia_index, limit=limit)
        if procs or platform.system() != "Windows":
            return procs
        return _list_windows_pdh_vram_processes(None, limit=limit)
    if platform.system() == "Linux":
        return _list_linux_drm_vram_processes(limit=limit)
    if platform.system() == "Windows":
        if _find_nvidia_smi():
            procs = _list_nvidia_vram_processes(None, limit=limit)
            if procs:
                return procs
        return _list_windows_pdh_vram_processes(None, limit=limit)
    if _find_nvidia_smi():
        return _list_nvidia_vram_processes(None, limit=limit)
    return []


def merge_ollama_vram_processes(
    procs: list[VramProcess],
    loaded_models: list[dict[str, Any]],
    limit: int = 5,
) -> list[VramProcess]:
    """Merge Ollama /api/ps VRAM into the process list when Docker/root hides ollama's /proc fdinfo."""
    merged = list(procs)
    if loaded_models:
        ollama_vram = sum(int(m.get("size_vram_bytes") or 0) for m in loaded_models)
        has_ollama_proc = any(
            "ollama" in p.name.lower() and p.vram_bytes >= max(256 * MIB, int(ollama_vram * 0.5))
            for p in merged
        )
        if ollama_vram > 0 and not has_ollama_proc:
            first_name = str(loaded_models[0].get("name") or "model")
            extra = f"+{len(loaded_models) - 1}" if len(loaded_models) > 1 else ""
            label = f"ollama ({first_name}{extra})"
            merged.append(VramProcess(pid=0, name=label, vram_bytes=ollama_vram, source="ollama"))
    merged.sort(key=lambda p: p.vram_bytes, reverse=True)
    return merged[: max(limit, 1)]


class MemorySampler:
    """Background polling thread capturing true peak VRAM, GTT, RAM, temp, and power."""

    def __init__(self, gpu: GpuDevice | None, interval: float = DEFAULT_SAMPLE_INTERVAL_SEC) -> None:
        self.gpu = gpu
        self.interval = max(interval, 0.15) if (gpu and (gpu.vendor == "nvidia" or gpu.windows_luid is not None)) else interval
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._peak = MemoryPeak()
        self._lock = threading.Lock()

    def _sample_once(self, is_first: bool = False) -> None:
        gpu_snap = self.gpu.read() if self.gpu else None
        ram_snap = read_ram_snapshot()

        with self._lock:
            self._peak.samples += 1
            if gpu_snap is not None:
                if is_first or self._peak.start_vram is None:
                    self._peak.start_vram = gpu_snap.vram_used
                if self._peak.peak_vram is None or gpu_snap.vram_used > self._peak.peak_vram:
                    self._peak.peak_vram = gpu_snap.vram_used
                self._peak.end_vram = gpu_snap.vram_used

                if gpu_snap.gtt_used is not None:
                    if is_first or self._peak.start_gtt is None:
                        self._peak.start_gtt = gpu_snap.gtt_used
                    if self._peak.peak_gtt is None or gpu_snap.gtt_used > self._peak.peak_gtt:
                        self._peak.peak_gtt = gpu_snap.gtt_used

                if gpu_snap.temp_c is not None:
                    if self._peak.peak_temp_c is None or gpu_snap.temp_c > self._peak.peak_temp_c:
                        self._peak.peak_temp_c = gpu_snap.temp_c
                if gpu_snap.power_w is not None:
                    if self._peak.peak_power_w is None or gpu_snap.power_w > self._peak.peak_power_w:
                        self._peak.peak_power_w = gpu_snap.power_w

            if ram_snap is not None:
                if is_first or self._peak.start_ram is None:
                    self._peak.start_ram = ram_snap.used
                if self._peak.peak_ram is None or ram_snap.used > self._peak.peak_ram:
                    self._peak.peak_ram = ram_snap.used

    def _loop(self) -> None:
        while not self._stop_event.wait(self.interval):
            self._sample_once()

    def start(self) -> None:
        self._sample_once(is_first=True)
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> MemoryPeak:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        self._sample_once()
        with self._lock:
            return MemoryPeak(**asdict(self._peak))
