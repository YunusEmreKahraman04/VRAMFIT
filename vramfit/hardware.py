"""Hardware discovery and live memory/thermal sampling (AMD Linux, NVIDIA, Apple Silicon)."""

from __future__ import annotations

import ctypes
import logging
import platform
import re
import shutil
import subprocess
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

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
    vendor: str  # "amd" | "nvidia" | "apple"
    name: str
    vram_total: int
    sysfs_path: Path | None = None
    nvidia_index: int | None = None

    def read(self) -> GpuSnapshot | None:
        if self.vendor == "amd" and self.sysfs_path is not None:
            return read_amd_sysfs_dir(self.sysfs_path)
        if self.vendor == "nvidia" and self.nvidia_index is not None:
            return _read_nvidia_smi_index(self.nvidia_index)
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


def _discover_nvidia_gpus() -> list[GpuDevice]:
    gpus: list[GpuDevice] = []
    if not shutil.which("nvidia-smi"):
        return gpus
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,name,memory.total,memory.used", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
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
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "-i",
                str(index),
                "--query-gpu=memory.total,memory.used,utilization.gpu,temperature.gpu,power.draw",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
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
    """Discover NVIDIA, AMD, and Apple Silicon GPUs, sorted by VRAM descending (discrete first)."""
    gpus = _discover_nvidia_gpus() + _discover_amd_gpus() + _discover_apple_gpus()
    gpus.sort(key=lambda g: g.vram_total, reverse=True)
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
    if not shutil.which("nvidia-smi"):
        return []
    cmd = ["nvidia-smi"]
    if gpu_index is not None:
        cmd.extend(["-i", str(gpu_index)])
    cmd.extend(["--query-compute-apps=pid,process_name,used_gpu_memory", "--format=csv,noheader,nounits"])
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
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
    if gpu is not None and gpu.vendor == "nvidia":
        return _list_nvidia_vram_processes(gpu.nvidia_index, limit=limit)
    if platform.system() == "Linux":
        return _list_linux_drm_vram_processes(limit=limit)
    if shutil.which("nvidia-smi"):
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
        self.interval = max(interval, 0.15) if (gpu and gpu.vendor == "nvidia") else interval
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
