#!/usr/bin/env python3
"""
vramfit — Yerel LLM Bağlam (Context) ve KV-Cache Profilleme Aracı (MVP)

Tek dosya, sıfır harici bağımlılık (yalnızca Python 3 standart kütüphanesi).
İki çalışma modunu destekler:
  1) Yönetilen Mod (--model path/to/model.gguf):
     llama-server'ı her (KV-Cache x Context) kombinasyonu için otomatik başlatır,
     gerçek baz/tepe VRAM, AMD GTT / RAM taşması, prefill ve generation hızlarını
     ölçer, ardından önerilen llama-server komutunu üretir.
  2) Harici Endpoint Modu (--url http://127.0.0.1:8080):
     Hali hazırda çalışan OpenAI-uyumlu bir sunucuya (llama-server, Ollama,
     LM Studio, vLLM) bağlanır ve artan bağlam doluluklarında bellek ve hız
     eğrisini ölçer.

Örnekler:
  python3 bench.py --probe
  python3 bench.py --model /path/to/model.gguf
  python3 bench.py --model /path/to/model.gguf --ctx 4096,8192,16384,32768 --kv f16,q8_0,q4_0
  python3 bench.py --url http://127.0.0.1:8080 --ctx 2048,4096,8192,16384
"""

from __future__ import annotations

import argparse
import collections
import ctypes
import http.client
import json
import os
import platform
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

# =============================================================================
# VARSAYILAN AYARLAR (Dosya başından kolayca düzenlenebilir)
# =============================================================================
DEFAULT_ENDPOINT = "http://127.0.0.1:8080"
DEFAULT_LLAMA_SERVER_BIN = "llama-server"
DEFAULT_MANAGED_PORT = 18080          # Yönetilen modda mevcut servislerle çakışmaması için port

# None bırakılırsa algılanan GPU VRAM boyutuna göre otomatik seçilir:
#   <= 8 GB VRAM  -> [2048, 4096, 8192, 16384]
#   9-15 GB VRAM  -> [4096, 8192, 16384, 32768]
#   >= 16 GB VRAM -> [4096, 8192, 16384, 32768, 65536]
DEFAULT_CONTEXTS: list[int] | None = None
DEFAULT_KV_CACHE_TYPES = ["f16", "q8_0", "q4_0"]  # "q8_0" (K=V) veya "q8_0/q4_0" (K/V ayrı)
DEFAULT_FLASH_ATTN = "on"             # "on", "off", "auto", "none"
DEFAULT_GPU_LAYERS = 999              # -ngl değeri (tüm katmanları GPU'ya al)

DEFAULT_FILL_RATIO = 0.75             # Hedef bağlam doluluk oranı (%75)
DEFAULT_MAX_TOKENS = 128              # Her adımda üretilecek sabit token sayısı
DEFAULT_VRAM_LIMIT_PCT = 92.0         # VRAM güvenlik eşiği (%)
DEFAULT_GTT_SPILL_MB = 512.0          # AMD GTT taşma uyarısı/durdurma eşiği (MiB)
DEFAULT_RAM_SPILL_MB = 1024.0         # Sistem RAM taşması eşiği (MiB, hız düşüşüyle birlikte)
DEFAULT_GEN_DROP_PCT = 45.0           # Hız uçurumu tespiti (baz gen t/s'ye göre % düşüş)
DEFAULT_TIMEOUT_SEC = 300             # Tek istek zaman aşımı (saniye)
DEFAULT_STARTUP_TIMEOUT_SEC = 180     # llama-server model yükleme zaman aşımı (saniye)
DEFAULT_SAMPLE_INTERVAL_SEC = 0.05    # Arka plan peak VRAM örnekleme aralığı (50 ms)

# =============================================================================
# VERİ MODELLERİ
# =============================================================================

VRAMFIT_VERSION = "0.2.1"

MIB = 1024 * 1024
GIB = 1024 * 1024 * 1024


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
    vendor: str           # "amd" | "nvidia" | "apple"
    name: str
    vram_total: int
    sysfs_path: Path | None = None
    nvidia_index: int | None = None

    def read(self) -> GpuSnapshot | None:
        if self.vendor == "amd" and self.sysfs_path is not None:
            return _read_amd_sysfs(self.sysfs_path)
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


@dataclass
class BenchResult:
    context: int
    kv_cache: str
    target_prompt_tokens: int
    actual_prompt_tokens: int | None = None
    generated_tokens: int | None = None
    base_vram_bytes: int | None = None
    peak_vram_bytes: int | None = None
    vram_total_bytes: int | None = None
    vram_peak_pct: float | None = None
    gtt_delta_bytes: int | None = None
    ram_delta_bytes: int | None = None
    prefill_tps: float | None = None
    gen_tps: float | None = None
    ttft_sec: float | None = None
    total_sec: float | None = None
    peak_temp_c: float | None = None
    peak_power_w: float | None = None
    gpu_split_pct: float | None = None
    reported_context_length: int | None = None
    timing_source: str = ""          # "llama_timings" | "ollama_native" | "stream_ttft" | "wall_clock"
    status: str = "OK"               # OK | SPILL | CPU_SPLIT | CAPPED | TRUNCATED | LIMIT | OOM | TIMEOUT | ERROR | SKIPPED
    note: str = ""
    kv_k: str | None = None
    kv_v: str | None = None


# =============================================================================
# SİSTEM RAM & GPU OKUMA (AMD sysfs + NVIDIA nvidia-smi)
# =============================================================================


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
        except OSError:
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
        except Exception:
            return None

    if system == "Darwin":
        try:
            total_s = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=3, check=False).stdout.strip()
            total = int(total_s)
            vm_out = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=3, check=False).stdout
            ps_m = re.search(r"page size of (\d+) bytes", vm_out)
            page_size = int(ps_m.group(1)) if ps_m else 16384
            pages: dict[str, int] = {}
            for line in vm_out.splitlines():
                m = re.match(r"^([^:]+):\s+(\d+)", line.strip())
                if m:
                    pages[m.group(1).strip().lower()] = int(m.group(2))
            free_p = pages.get("pages free", 0) + pages.get("pages speculative", 0) + pages.get("pages purgeable", 0) + pages.get("pages inactive", 0)
            avail = min(total, free_p * page_size)
            return RamSnapshot(total=total, used=max(0, total - avail), available=avail)
        except Exception:
            return None

    return None


def _read_int_file(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _read_amd_hwmon_metrics(device_dir: Path) -> tuple[float | None, float | None]:
    """AMD hwmon dizininden sıcaklık (°C) ve anlık güç (W) okur."""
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
    except OSError:
        pass
    return temp_c, power_w


def _read_amd_sysfs(device_dir: Path) -> GpuSnapshot | None:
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
    uevent = device_dir / "uevent"
    try:
        for line in uevent.read_text(encoding="utf-8").splitlines():
            if line.startswith("PCI_SLOT_NAME="):
                slot = line.split("=", 1)[1].strip()
                break
    except OSError:
        pass

    if slot and shutil.which("lspci"):
        try:
            proc = subprocess.run(
                ["lspci", "-s", slot],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            out = proc.stdout.strip()
            if out:
                # Örn: "03:00.0 VGA compatible controller: Advanced Micro Devices, Inc. [AMD/ATI] Navi 31 [Radeon RX 7900 XT/...] (rev cc)"
                desc = out.split(": ", 1)[1] if ": " in out else out
                desc = re.sub(r"\s*\(rev [^)]+\)\s*$", "", desc)
                desc = desc.replace("Advanced Micro Devices, Inc. [AMD/ATI] ", "AMD ")
                return desc.strip()
        except Exception:
            pass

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
        snap = _read_amd_sysfs(dev)
        if snap is None:
            continue
        name = _resolve_amd_name(card.name, dev)
        gpus.append(
            GpuDevice(
                id=f"amd:{card.name}",
                vendor="amd",
                name=name,
                vram_total=snap.vram_total,
                sysfs_path=dev,
            )
        )
    return gpus


def _discover_nvidia_gpus() -> list[GpuDevice]:
    gpus: list[GpuDevice] = []
    if not shutil.which("nvidia-smi"):
        return gpus
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=index,name,memory.total,memory.used",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            return gpus
        for line in proc.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 4:
                continue
            idx = int(parts[0])
            name = parts[1]
            total_mib = float(parts[2])
            gpus.append(
                GpuDevice(
                    id=f"nvidia:{idx}",
                    vendor="nvidia",
                    name=name,
                    vram_total=int(total_mib * MIB),
                    nvidia_index=idx,
                )
            )
    except Exception:
        return gpus
    return gpus


def _parse_optional_float(val: str) -> float | None:
    s = val.strip()
    if not s or s.upper() in ("N/A", "[N/A]", "[NOT SUPPORTED]"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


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
        )
        if proc.returncode != 0:
            return None
        line = proc.stdout.strip().splitlines()[0]
        parts = [p.strip() for p in line.split(",")]
        total_mib, used_mib = float(parts[0]), float(parts[1])
        util = _parse_optional_float(parts[2]) if len(parts) > 2 else None
        temp = _parse_optional_float(parts[3]) if len(parts) > 3 else None
        power = _parse_optional_float(parts[4]) if len(parts) > 4 else None
        return GpuSnapshot(
            vram_total=int(total_mib * MIB),
            vram_used=int(used_mib * MIB),
            gpu_util_pct=util,
            temp_c=temp,
            power_w=power,
        )
    except Exception:
        return None


def _discover_apple_gpus() -> list[GpuDevice]:
    if platform.system() != "Darwin":
        return []
    ram = read_ram_snapshot()
    if ram is None:
        return []
    brand = "Apple Silicon (Unified Memory)"
    try:
        out = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True, timeout=3, check=False).stdout.strip()
        if out:
            brand = f"{out} (Unified Memory)"
    except Exception:
        pass
    return [GpuDevice(id="apple:0", vendor="apple", name=brand, vram_total=ram.total)]


def discover_gpus() -> list[GpuDevice]:
    # NVIDIA, AMD ve macOS Apple Silicon kartlarını topla; en yüksek VRAM'li ayrık GPU'yu başa al
    gpus = _discover_nvidia_gpus() + _discover_amd_gpus() + _discover_apple_gpus()
    gpus.sort(key=lambda g: g.vram_total, reverse=True)
    return gpus


def select_gpu(gpus: list[GpuDevice], selector: str | None) -> GpuDevice | None:
    if not gpus:
        return None
    if not selector:
        return gpus[0]  # En yüksek VRAM'li ayrık GPU (iGPU tuzağından kaçınır)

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
        f"--gpu '{selector}' eşleşmedi. Bulunan GPU'lar: "
        + ", ".join(f"{g.id} ({g.name})" for g in gpus)
    )


# =============================================================================
# ARKA PLAN BELLEK ÖRNEKLEYİCİ (PEAK VRAM / GTT / RAM)
# =============================================================================


class MemorySampler:
    """Test isteği sürerken arka planda periyodik VRAM/GTT/RAM örneklemesi yapar."""

    def __init__(self, gpu: GpuDevice | None, interval: float = DEFAULT_SAMPLE_INTERVAL_SEC) -> None:
        self.gpu = gpu
        # nvidia-smi alt süreç açtığı için biraz daha nazik aralık kullan (120 ms)
        self.interval = max(interval, 0.12) if (gpu and gpu.vendor == "nvidia") else interval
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


# =============================================================================
# SENTETİK PROMPT ÜRETİMİ VE TOKEN KALİBRASYONU
# =============================================================================

_CORPUS_PARAGRAPHS = [
    (
        "Modern transformer inference splits work into two distinct phases: prompt evaluation "
        "(prefill), which is largely compute-bound due to batched matrix multiplications across "
        "all input tokens, and autoregressive decoding (generation), which is typically "
        "memory-bandwidth-bound because each step reads model weights and the growing KV-cache."
    ),
    (
        "When the context window expands from four thousand to thirty-two thousand tokens, "
        "KV-cache memory scales linearly with sequence length, layer count, and key-value heads, "
        "while attention scratchpad buffers can spike sharply during prefill unless Flash Attention "
        "is enabled in the runtime backend."
    ),
    (
        "Quantizing key and value caches from FP16 down to Q8_0 or Q4_0 cuts cache footprint "
        "roughly in half or to a quarter, allowing larger contexts to remain strictly inside "
        "dedicated GPU VRAM instead of silently spilling across the PCIe bus into host memory."
    ),
    (
        "On Linux AMD systems using amdgpu, memory pressure beyond dedicated VRAM first appears "
        "as a rapid climb in GTT allocation, accompanied by a sharp cliff in token generation "
        "throughput long before the process triggers a hard out-of-memory failure."
    ),
    (
        "Practical local benchmarking must also defeat server-side prefix caching by injecting "
        "a unique non-repeating header at the start of every measurement prompt, guaranteeing "
        "that reported prefill rates reflect full prompt processing rather than cached reuse."
    ),
    (
        "Balanced systems engineering evaluates not only peak capacity, but also sustained "
        "responsiveness: time to first token governs interactive feel for long documents, "
        "whereas steady decode speed determines usability for streaming code and summaries."
    ),
]


def _build_text_for_char_len(target_chars: int, run_tag: str) -> str:
    header = (
        f"[vramfit-nonce:{run_tag}] Below are technical telemetry notes. "
        "Read them carefully; you will summarize the main themes at the end.\n\n"
    )
    footer = (
        "\n\nTask: Write a thorough, continuous technical summary of the notes above in plain "
        "prose without bullet points or short answers. Continue writing in detail until stopped."
    )
    budget = max(120, target_chars - len(header) - len(footer))
    chunks: list[str] = []
    acc = 0
    idx = 0
    while acc < budget:
        para = f"(Section {idx + 1}, ref {run_tag[:6]}-{idx:04d}) {_CORPUS_PARAGRAPHS[idx % len(_CORPUS_PARAGRAPHS)]}\n\n"
        chunks.append(para)
        acc += len(para)
        idx += 1
    body = "".join(chunks)[:budget]
    return header + body + footer


class TokenCalibrator:
    """Hedef token sayısını tutturmak için /tokenize veya gözlenen orandan kalibrasyon yapar."""

    def __init__(self, base_url: str, timeout: float = 15.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.chars_per_token: float = 4.0
        self._tokenize_supported: bool | None = None

    def _try_tokenize(self, text: str) -> int | None:
        if self._tokenize_supported is False:
            return None
        try:
            status, body = _http_json_post(
                f"{self.base_url}/tokenize",
                {"content": text},
                timeout=self.timeout,
            )
            if status == 200 and isinstance(body, dict) and isinstance(body.get("tokens"), list):
                self._tokenize_supported = True
                return len(body["tokens"])
            self._tokenize_supported = False
        except Exception:
            self._tokenize_supported = False
        return None

    def calibrate_if_possible(self) -> None:
        sample = _build_text_for_char_len(2400, "calib000")
        tok = self._try_tokenize(sample)
        if tok and tok > 0:
            self.chars_per_token = len(sample) / tok

    def update_from_observation(self, text: str, actual_prompt_tokens: int | None) -> None:
        if actual_prompt_tokens and actual_prompt_tokens > 32:
            # Chat şablonu yükünü (~24 token) kabaca düşerek oranı yumuşakça güncelle
            effective_tokens = max(16, actual_prompt_tokens - 24)
            observed = len(text) / effective_tokens
            if 1.5 <= observed <= 8.0:
                self.chars_per_token = 0.3 * self.chars_per_token + 0.7 * observed

    def build_prompt(self, target_tokens: int) -> str:
        run_tag = uuid.uuid4().hex[:12]
        # Chat şablonu ve sistem yükü için ~32 token pay bırak
        content_tokens = max(64, target_tokens - 32)
        est_chars = int(content_tokens * self.chars_per_token)
        prompt = _build_text_for_char_len(est_chars, run_tag)

        # /tokenize destekleniyorsa tek adımda ince ayar yap
        if self._tokenize_supported is not False:
            tok_count = self._try_tokenize(prompt)
            if tok_count and tok_count > 0:
                self.chars_per_token = len(prompt) / tok_count
                err = abs(tok_count - content_tokens) / max(1, content_tokens)
                if err > 0.04:
                    adjusted_chars = int(content_tokens * self.chars_per_token)
                    prompt = _build_text_for_char_len(adjusted_chars, run_tag)
        return prompt


# =============================================================================
# HTTP İSTEMCİSİ (STDLIB, SSE STREAMING + LLAMA TIMINGS DESTEKLİ)
# =============================================================================


def _open_http_connection(url: str, timeout: float) -> tuple[http.client.HTTPConnection, str]:
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or "127.0.0.1"
    is_https = parsed.scheme == "https"
    port = parsed.port or (443 if is_https else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    conn: http.client.HTTPConnection
    if is_https:
        conn = http.client.HTTPSConnection(host, port, timeout=timeout)
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    return conn, path


def _http_json_get(url: str, timeout: float = 5.0) -> tuple[int, Any]:
    conn, path = _open_http_connection(url, timeout)
    try:
        conn.request("GET", path, headers={"Accept": "application/json"})
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            data = raw
        return resp.status, data
    finally:
        conn.close()


def _http_json_post(url: str, payload: dict[str, Any], timeout: float = 15.0) -> tuple[int, Any]:
    conn, path = _open_http_connection(url, timeout)
    body_bytes = json.dumps(payload).encode("utf-8")
    try:
        conn.request(
            "POST",
            path,
            body=body_bytes,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            data = raw
        return resp.status, data
    finally:
        conn.close()


def detect_endpoint_model_name(base_url: str, timeout: float = 10.0) -> str | None:
    try:
        status, data = _http_json_get(f"{base_url.rstrip('/')}/v1/models", timeout=timeout)
        if status == 200 and isinstance(data, dict):
            models = data.get("data")
            if isinstance(models, list) and models:
                first = models[0]
                if isinstance(first, dict) and first.get("id"):
                    return str(first["id"])
    except Exception:
        pass
    return None


@dataclass
class CompletionMetrics:
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    prefill_tps: float | None = None
    gen_tps: float | None = None
    ttft_sec: float | None = None
    total_sec: float | None = None
    timing_source: str = ""
    http_status: int = 200
    error_message: str = ""


def run_chat_completion_stream(
    base_url: str,
    prompt: str,
    max_tokens: int,
    model_name: str,
    timeout: float,
    api_key: str | None = None,
    send_cache_prompt_false: bool = False,
) -> CompletionMetrics:
    """
    /v1/chat/completions endpoint'ine streaming istek atar.
    1) llama-server'ın native `timings` bloğu varsa en yüksek doğruluk için onu kullanır.
    2) Yoksa SSE ilk token süresi (TTFT) + toplam süre ile prefill/gen t/s hesaplar.
    """
    url = f"{base_url.rstrip('/')}/v1/chat/completions"
    payload: dict[str, Any] = {
        "model": model_name,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0.0,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if send_cache_prompt_false:
        payload["cache_prompt"] = False

    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream, application/json",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    metrics = CompletionMetrics()
    conn, path = _open_http_connection(url, timeout)
    t_start = time.perf_counter()
    t_first_token: float | None = None
    chunk_token_estimate = 0
    timings_obj: dict[str, Any] | None = None
    usage_obj: dict[str, Any] | None = None

    try:
        conn.request("POST", path, body=json.dumps(payload).encode("utf-8"), headers=headers)
        resp = conn.getresponse()
        metrics.http_status = resp.status
        content_type = (resp.getheader("Content-Type") or "").lower()

        if resp.status != 200:
            err_raw = resp.read(4096).decode("utf-8", errors="replace").strip()
            metrics.error_message = f"HTTP {resp.status}: {err_raw[:240]}"
            metrics.total_sec = time.perf_counter() - t_start
            return metrics

        # Sunucu stream yerine tek seferde JSON döndüyse
        if "text/event-stream" not in content_type and "application/json" in content_type:
            raw = resp.read().decode("utf-8", errors="replace")
            t_end = time.perf_counter()
            data = json.loads(raw)
            if isinstance(data, dict):
                usage_obj = data.get("usage")
                timings_obj = data.get("timings")
            metrics.total_sec = t_end - t_start
        else:
            # SSE akışını satır satır oku
            while True:
                raw_line = resp.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    event = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue

                if isinstance(event.get("timings"), dict):
                    timings_obj = event["timings"]
                if isinstance(event.get("usage"), dict):
                    usage_obj = event["usage"]

                choices = event.get("choices")
                if isinstance(choices, list) and choices:
                    delta = choices[0].get("delta") or {}
                    text_piece = delta.get("content") or delta.get("reasoning_content") or ""
                    if text_piece:
                        if t_first_token is None:
                            t_first_token = time.perf_counter()
                        chunk_token_estimate += 1

            t_end = time.perf_counter()
            metrics.total_sec = t_end - t_start

    except (socket.timeout, TimeoutError):
        metrics.http_status = 0
        metrics.error_message = f"TIMEOUT ({timeout:.0f}s)"
        metrics.total_sec = time.perf_counter() - t_start
        return metrics
    except (http.client.HTTPException, ConnectionError, OSError) as exc:
        metrics.http_status = 0
        metrics.error_message = f"CONNECTION_ERROR: {exc}"
        metrics.total_sec = time.perf_counter() - t_start
        return metrics
    finally:
        conn.close()

    if t_first_token is not None:
        metrics.ttft_sec = max(1e-6, t_first_token - t_start)

    # Usage'dan token sayılarını al
    if isinstance(usage_obj, dict):
        if usage_obj.get("prompt_tokens") is not None:
            metrics.prompt_tokens = int(usage_obj["prompt_tokens"])
        if usage_obj.get("completion_tokens") is not None:
            metrics.completion_tokens = int(usage_obj["completion_tokens"])

    # 1) Öncelik: llama-server'ın native timings verisi
    if isinstance(timings_obj, dict):
        p_n = timings_obj.get("prompt_n")
        g_n = timings_obj.get("predicted_n")
        p_tps = timings_obj.get("prompt_per_second")
        g_tps = timings_obj.get("predicted_per_second")
        p_ms = timings_obj.get("prompt_ms")
        g_ms = timings_obj.get("predicted_ms")

        if p_n is not None and int(p_n) > 0:
            metrics.prompt_tokens = int(p_n)
        if g_n is not None and int(g_n) > 0:
            metrics.completion_tokens = int(g_n)

        if p_tps is not None and float(p_tps) > 0:
            metrics.prefill_tps = float(p_tps)
        elif p_n and p_ms and float(p_ms) > 0:
            metrics.prefill_tps = float(p_n) / (float(p_ms) / 1000.0)

        if g_tps is not None and float(g_tps) > 0:
            metrics.gen_tps = float(g_tps)
        elif g_n and g_ms and float(g_ms) > 0:
            metrics.gen_tps = float(g_n) / (float(g_ms) / 1000.0)

        if metrics.prefill_tps is not None or metrics.gen_tps is not None:
            metrics.timing_source = "llama_timings"

    # 2) Fallback: SSE TTFT + decode süresi
    if metrics.completion_tokens is None and chunk_token_estimate > 0:
        metrics.completion_tokens = chunk_token_estimate

    if metrics.prefill_tps is None and metrics.ttft_sec and metrics.prompt_tokens:
        metrics.prefill_tps = metrics.prompt_tokens / metrics.ttft_sec
        metrics.timing_source = metrics.timing_source or "stream_ttft"

    if (
        metrics.gen_tps is None
        and metrics.ttft_sec is not None
        and metrics.total_sec is not None
        and metrics.completion_tokens
    ):
        decode_sec = max(1e-6, metrics.total_sec - metrics.ttft_sec)
        decode_tokens = max(1, metrics.completion_tokens - 1) if metrics.completion_tokens > 1 else 1
        metrics.gen_tps = decode_tokens / decode_sec
        metrics.timing_source = metrics.timing_source or "stream_ttft"

    # 3) Son çare (stream olmayan, timings vermeyen endpoint)
    if metrics.gen_tps is None and metrics.total_sec and metrics.completion_tokens:
        metrics.gen_tps = metrics.completion_tokens / max(1e-6, metrics.total_sec)
        metrics.timing_source = metrics.timing_source or "wall_clock"

    return metrics


def is_ollama_endpoint(base_url: str, timeout: float = 5.0) -> bool:
    """Sunucunun Ollama olup olmadığını /api/version üzerinden kontrol eder."""
    try:
        status, data = _http_json_get(f"{base_url.rstrip('/')}/api/version", timeout=timeout)
        return status == 200 and isinstance(data, dict) and "version" in data
    except Exception:
        return False


def query_ollama_ps(base_url: str, timeout: float = 3.0) -> list[dict[str, Any]]:
    """
    Ollama /api/ps çıktısından yüklü modelleri ve GPU/CPU bölünme oranını döndürür.
    Her öğe: {name, size_bytes, size_vram_bytes, gpu_pct, context_length, quant}
    """
    out: list[dict[str, Any]] = []
    try:
        status, data = _http_json_get(f"{base_url.rstrip('/')}/api/ps", timeout=timeout)
        if status != 200 or not isinstance(data, dict):
            return out
        for m in data.get("models") or []:
            if not isinstance(m, dict):
                continue
            size = int(m.get("size") or 0)
            vram = int(m.get("size_vram") or 0)
            gpu_pct = round((vram / size) * 100.0, 1) if size > 0 else 0.0
            details = m.get("details") if isinstance(m.get("details"), dict) else {}
            out.append(
                {
                    "name": str(m.get("name") or m.get("model") or ""),
                    "size_bytes": size,
                    "size_vram_bytes": vram,
                    "gpu_pct": gpu_pct,
                    "context_length": m.get("context_length"),
                    "quant": str(details.get("quantization_level") or ""),
                }
            )
    except Exception:
        pass
    return out


def unload_ollama_model(base_url: str, model_name: str, timeout: float = 10.0) -> bool:
    """Ollama'da yüklü bir modeli keep_alive=0 ile anında VRAM'den boşaltır."""
    try:
        status, _ = _http_json_post(
            f"{base_url.rstrip('/')}/api/generate",
            {"model": model_name, "keep_alive": 0},
            timeout=timeout,
        )
        return status == 200
    except Exception:
        return False


def run_ollama_chat_stream(
    base_url: str,
    prompt: str,
    ctx_size: int,
    max_tokens: int,
    model_name: str,
    timeout: float,
    no_think: bool = False,
) -> CompletionMetrics:
    """
    Ollama native /api/chat endpoint'ini kullanır.
    options.num_ctx ile her adımda gerçek KV-cache boyutunu değiştirir ve
    Ollama'nın nanosaniye hassasiyetli prompt_eval / eval metriklerini okur.
    """
    url = f"{base_url.rstrip('/')}/api/chat"
    payload: dict[str, Any] = {
        "model": model_name,
        "messages": [{"role": "user", "content": prompt}],
        "stream": True,
        "keep_alive": "5m",
        "options": {
            "num_ctx": ctx_size,
            "num_predict": max_tokens,
            "temperature": 0.0,
        },
    }
    if no_think:
        payload["think"] = False

    metrics = CompletionMetrics()
    conn, path = _open_http_connection(url, timeout)
    t_start = time.perf_counter()
    t_first_token: float | None = None
    final_obj: dict[str, Any] | None = None

    try:
        conn.request(
            "POST",
            path,
            body=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/x-ndjson, application/json"},
        )
        resp = conn.getresponse()
        metrics.http_status = resp.status
        if resp.status != 200:
            err_raw = resp.read(4096).decode("utf-8", errors="replace").strip()
            metrics.error_message = f"HTTP {resp.status}: {err_raw[:240]}"
            metrics.total_sec = time.perf_counter() - t_start
            return metrics

        while True:
            raw_line = resp.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if obj.get("error"):
                metrics.error_message = str(obj["error"])[:240]
                metrics.total_sec = time.perf_counter() - t_start
                return metrics
            msg = obj.get("message") or {}
            if isinstance(msg, dict) and (msg.get("content") or msg.get("thinking")):
                if t_first_token is None:
                    t_first_token = time.perf_counter()
            if obj.get("done") is True:
                final_obj = obj
                break

        metrics.total_sec = time.perf_counter() - t_start
    except (socket.timeout, TimeoutError):
        metrics.http_status = 0
        metrics.error_message = f"TIMEOUT ({timeout:.0f}s)"
        metrics.total_sec = time.perf_counter() - t_start
        return metrics
    except (http.client.HTTPException, ConnectionError, OSError) as exc:
        metrics.http_status = 0
        metrics.error_message = f"CONNECTION_ERROR: {exc}"
        metrics.total_sec = time.perf_counter() - t_start
        return metrics
    finally:
        conn.close()

    if t_first_token is not None:
        metrics.ttft_sec = max(1e-6, t_first_token - t_start)

    if isinstance(final_obj, dict):
        p_cnt = final_obj.get("prompt_eval_count")
        p_dur_ns = final_obj.get("prompt_eval_duration")
        e_cnt = final_obj.get("eval_count")
        e_dur_ns = final_obj.get("eval_duration")

        if p_cnt is not None and int(p_cnt) > 0:
            metrics.prompt_tokens = int(p_cnt)
        if e_cnt is not None and int(e_cnt) > 0:
            metrics.completion_tokens = int(e_cnt)
        if p_cnt and p_dur_ns and int(p_dur_ns) > 0:
            metrics.prefill_tps = float(p_cnt) / (float(p_dur_ns) / 1e9)
            metrics.timing_source = "ollama_native"
        if e_cnt and e_dur_ns and int(e_dur_ns) > 0:
            metrics.gen_tps = float(e_cnt) / (float(e_dur_ns) / 1e9)
            metrics.timing_source = "ollama_native"

    return metrics


# =============================================================================
# YÖNETİLEN MOD: llama-server SÜREÇ YÖNETİCİSİ
# =============================================================================

_OOM_PATTERNS = (
    "out of memory",
    "failed to allocate",
    "cuda error: out of memory",
    "hiperroroutofmemory",
    "vk_error_out_of_device_memory",
    "not enough memory",
    "ggml_backend_sched_alloc_splits",
    "unable to allocate",
    "bad_alloc",
    "exceeds the available context",
)


def _looks_like_oom(text: str) -> bool:
    low = text.lower()
    return any(pat in low for pat in _OOM_PATTERNS)


def _detect_flash_attn_style(llama_bin: str) -> str:
    """
    llama-server --help çıktısına bakarak -fa bayrağının değer alıp almadığını algılar.
    Dönüş: "valued" (-fa on|off|auto) veya "flag" (eski sürümler: yalnızca -fa).
    """
    try:
        proc = subprocess.run(
            [llama_bin, "--help"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        help_text = proc.stdout + "\n" + proc.stderr
        if re.search(r"--flash-attn[^\n]*on\|off", help_text, re.IGNORECASE):
            return "valued"
        if "--flash-attn" in help_text:
            return "flag"
    except Exception:
        pass
    return "valued"


class LlamaServerManager:
    """Belirli (ctx, kv_k, kv_v) ayarı için llama-server başlatır ve temizce kapatır."""

    def __init__(
        self,
        binary: str,
        model_path: str,
        port: int,
        ctx_size: int,
        kv_k: str,
        kv_v: str,
        flash_attn: str,
        flash_attn_style: str,
        gpu_layers: int,
        extra_args: list[str],
    ) -> None:
        self.binary = binary
        self.model_path = model_path
        self.port = port
        self.ctx_size = ctx_size
        self.kv_k = kv_k
        self.kv_v = kv_v
        self.flash_attn = flash_attn
        self.flash_attn_style = flash_attn_style
        self.gpu_layers = gpu_layers
        self.extra_args = extra_args
        self.proc: subprocess.Popen[str] | None = None
        self._logs: collections.deque[str] = collections.deque(maxlen=80)
        self._log_thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def build_command(self) -> list[str]:
        cmd = [
            self.binary,
            "-m",
            self.model_path,
            "--host",
            "127.0.0.1",
            "--port",
            str(self.port),
            "-c",
            str(self.ctx_size),
            "-np",
            "1",
            "-ngl",
            str(self.gpu_layers),
            "-ctk",
            self.kv_k,
            "-ctv",
            self.kv_v,
        ]
        if self.flash_attn and self.flash_attn != "none":
            if self.flash_attn_style == "valued":
                cmd.extend(["-fa", self.flash_attn])
            elif self.flash_attn == "on":
                cmd.append("-fa")
        cmd.extend(self.extra_args)
        return cmd

    def _drain_logs(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        for line in self.proc.stdout:
            self._logs.append(line.rstrip())

    def recent_logs(self, n: int = 12) -> str:
        return "\n".join(list(self._logs)[-n:])

    def start_and_wait(
        self,
        startup_timeout: float,
        gpu: GpuDevice | None = None,
    ) -> tuple[bool, str]:
        cmd = self.build_command()
        try:
            self.proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
        except OSError as exc:
            return False, f"llama-server başlatılamadı: {exc}"

        self._log_thread = threading.Thread(target=self._drain_logs, daemon=True)
        self._log_thread.start()

        deadline = time.monotonic() + startup_timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                logs = self.recent_logs(20)
                if _looks_like_oom(logs):
                    return False, f"OOM: sunucu yükleme sırasında bellek yetersizliğiyle kapandı (kod {self.proc.returncode})"
                last_line = self._logs[-1] if self._logs else f"çıkış kodu {self.proc.returncode}"
                return False, f"Sunucu kapandı (kod {self.proc.returncode}): {last_line[:140]}"

            try:
                status, data = _http_json_get(f"{self.base_url}/health", timeout=2.0)
                if status == 200:
                    if isinstance(data, dict) and data.get("status") == "loading model":
                        time.sleep(0.4)
                        continue
                    # VRAM okumalarının oturması için kısa bekleme
                    time.sleep(0.35)
                    return True, "ok"
            except Exception:
                pass

            time.sleep(0.4)

        return False, f"TIMEOUT: llama-server {startup_timeout:.0f}s içinde hazır olmadı"

    def stop(self, gpu: GpuDevice | None = None, idle_vram: int | None = None) -> None:
        if self.proc is None:
            return
        try:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=6.0)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=4.0)
        except Exception:
            pass
        finally:
            self.proc = None

        # GPU belleğinin işletim sistemi tarafından geri bırakılması için kısa bekleme
        if gpu is not None and idle_vram is not None:
            wait_until = time.monotonic() + 4.0
            while time.monotonic() < wait_until:
                snap = gpu.read()
                if snap is not None and snap.vram_used <= idle_vram + 256 * MIB:
                    break
                time.sleep(0.2)
        else:
            time.sleep(0.4)


# =============================================================================
# YARDIMCI BİÇİMLENDİRME VE ÖNERİ MOTORU
# =============================================================================


def fmt_gb(n_bytes: int | None) -> str:
    if n_bytes is None:
        return "-"
    return f"{n_bytes / GIB:.2f} GB"


def fmt_delta_gb(n_bytes: int | None) -> str:
    if n_bytes is None:
        return "-"
    sign = "+" if n_bytes >= 0 else "-"
    return f"{sign}{abs(n_bytes) / GIB:.2f} GB"


def fmt_tps(val: float | None) -> str:
    if val is None:
        return "-"
    if val >= 100:
        return f"{val:.0f} t/s"
    return f"{val:.1f} t/s"


def parse_kv_spec(spec: str) -> tuple[str, str, str]:
    """'q8_0' -> ('q8_0', 'q8_0', 'q8_0/q8_0'), 'q8_0/q4_0' -> ('q8_0', 'q4_0', 'q8_0/q4_0')."""
    s = spec.strip()
    if "/" in s:
        k, v = [p.strip() for p in s.split("/", 1)]
    else:
        k, v = s, s
    return k, v, f"{k}/{v}"


def auto_contexts_for_gpu(gpu: GpuDevice | None) -> list[int]:
    if gpu is None:
        return [4096, 8192, 16384, 32768]
    vram_gb = gpu.vram_total / GIB
    if vram_gb <= 8.5:
        return [2048, 4096, 8192, 16384]
    if vram_gb < 15.5:
        return [4096, 8192, 16384, 32768]
    return [4096, 8192, 16384, 32768, 65536]


def pick_recommendations(results: list[BenchResult]) -> tuple[BenchResult | None, BenchResult | None]:
    """
    Döner: (sweet_spot, max_safe)
    - max_safe: Durumu OK olan en büyük context.
    - sweet_spot: Durumu OK olan ve en hızlı gözlenen gen_tps değerinin >= %70'ini
      koruyan en büyük context (eşitlikte daha yüksek KV hassasiyeti tercih edilir).
    """
    ok_runs = [r for r in results if r.status == "OK"]
    if not ok_runs:
        return None, None

    kv_rank = {"f16": 4, "bf16": 4, "q8_0": 3, "q5_1": 2, "q5_0": 2, "q4_1": 1, "q4_0": 1}

    def score_key(r: BenchResult) -> tuple[int, int, float]:
        k_score = kv_rank.get((r.kv_k or "").lower(), 0)
        v_score = kv_rank.get((r.kv_v or "").lower(), 0)
        return (r.context, k_score + v_score, r.gen_tps or 0.0)

    max_safe = max(ok_runs, key=score_key)

    valid_gens = [r.gen_tps for r in ok_runs if r.gen_tps is not None and r.gen_tps > 0]
    if not valid_gens:
        return max_safe, max_safe

    best_gen = max(valid_gens)
    fast_enough = [r for r in ok_runs if (r.gen_tps or 0.0) >= best_gen * 0.70]
    sweet_spot = max(fast_enough, key=score_key) if fast_enough else max_safe
    return sweet_spot, max_safe


def print_table(results: list[BenchResult], use_gtt_col: bool, sweet_spot: BenchResult | None) -> None:
    delta_header = "GTT Δ" if use_gtt_col else "RAM Δ"
    headers = [
        "Context",
        "KV-Cache",
        "Prompt",
        "Base VRAM",
        "Peak VRAM",
        "VRAM %",
        delta_header,
        "Prefill",
        "Gen",
        "Durum",
    ]
    rows: list[list[str]] = []
    for r in results:
        delta_val = r.gtt_delta_bytes if use_gtt_col else r.ram_delta_bytes
        status_str = r.status
        if sweet_spot is not None and r is sweet_spot:
            status_str = f"{r.status} ★"
        elif r.note and r.status not in ("OK", "SKIPPED"):
            short_note = r.note if len(r.note) <= 34 else r.note[:31] + "..."
            status_str = f"{r.status} ({short_note})"

        rows.append(
            [
                str(r.context),
                r.kv_cache,
                str(r.actual_prompt_tokens) if r.actual_prompt_tokens is not None else f"~{r.target_prompt_tokens}",
                fmt_gb(r.base_vram_bytes),
                fmt_gb(r.peak_vram_bytes),
                f"{r.vram_peak_pct:.1f}%" if r.vram_peak_pct is not None else "-",
                fmt_delta_gb(delta_val),
                fmt_tps(r.prefill_tps),
                fmt_tps(r.gen_tps),
                status_str,
            ]
        )

    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def fmt_row(cells: list[str]) -> str:
        out = []
        for i, cell in enumerate(cells):
            if i in (0, 2, 3, 4, 5, 6, 7, 8):
                out.append(cell.rjust(widths[i]))
            else:
                out.append(cell.ljust(widths[i]))
        return "  ".join(out)

    sep = "-" * len(fmt_row(headers))
    print()
    print(fmt_row(headers))
    print(sep)
    for row in rows:
        print(fmt_row(row))
    print(sep)


# =============================================================================
# ANA TEST AKIŞI (DEĞERLENDİRME + İKİ MOD)
# =============================================================================


def _evaluate_step_safety(
    res: BenchResult,
    vram_limit_pct: float,
    gtt_spill_mb: float,
    ram_spill_mb: float,
    gen_drop_pct: float,
    baseline_gen_tps: float | None,
    stop_on_spill: bool,
) -> bool:
    """
    Sonucun status alanını belirler ve daha ağır context'lerin durdurulup
    durdurulmayacağını (should_stop_tier) döndürür.
    """
    if res.status in ("OOM", "TIMEOUT", "ERROR", "LIMIT"):
        return True

    if res.vram_peak_pct is not None and res.vram_peak_pct >= vram_limit_pct:
        res.status = "LIMIT"
        res.note = f"VRAM >= {vram_limit_pct:.0f}%"
        return True

    # AMD GTT taşması kontrolü
    if res.gtt_delta_bytes is not None and res.gtt_delta_bytes >= int(gtt_spill_mb * MIB):
        res.status = "SPILL"
        res.note = f"GTT +{res.gtt_delta_bytes / MIB:.0f} MiB"
        return stop_on_spill

    # Sistem RAM taşması + hız uçurumu kontrolü (özellikle NVIDIA / unified memory)
    gen_dropped = (
        baseline_gen_tps is not None
        and baseline_gen_tps > 0
        and res.gen_tps is not None
        and ((baseline_gen_tps - res.gen_tps) / baseline_gen_tps) * 100.0 >= gen_drop_pct
    )
    ram_spilled = res.ram_delta_bytes is not None and res.ram_delta_bytes >= int(ram_spill_mb * MIB)
    if ram_spilled and gen_dropped:
        drop_pct = ((baseline_gen_tps - res.gen_tps) / baseline_gen_tps) * 100.0  # type: ignore[operator]
        res.status = "SPILL"
        res.note = f"RAM +{res.ram_delta_bytes / MIB:.0f} MiB, Gen -{drop_pct:.0f}%"
        return stop_on_spill

    res.status = "OK"
    return False


def _log(args: argparse.Namespace, msg: str) -> None:
    """--jsonl-events aktifken insan-okunur logları stderr'e yazar; stdout saf JSONL kalır."""
    stream = sys.stderr if getattr(args, "jsonl_events", False) else sys.stdout
    print(msg, file=stream, flush=True)


def _emit_event(args: argparse.Namespace, event: str, **payload: Any) -> None:
    if not getattr(args, "jsonl_events", False):
        return
    obj = {"event": event, **payload}
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def _check_early_eos_note(res: BenchResult, max_tokens: int) -> None:
    if (
        res.status == "OK"
        and res.generated_tokens is not None
        and max_tokens >= 32
        and res.generated_tokens < max(8, int(max_tokens * 0.25))
    ):
        extra = f"kısa çıktı ({res.generated_tokens}/{max_tokens} tok)"
        res.note = f"{res.note}; {extra}" if res.note else extra


def run_managed_mode(
    args: argparse.Namespace,
    gpu: GpuDevice | None,
    contexts: list[int],
    kv_specs: list[tuple[str, str, str]],
) -> list[BenchResult]:
    llama_bin = shutil.which(args.llama_server) or args.llama_server
    if not Path(llama_bin).exists() and shutil.which(llama_bin) is None:
        print(
            f"[HATA] llama-server bulunamadı: '{args.llama_server}'\n"
            "  - PATH içinde kurulu değilse --llama-server /tam/yol/llama-server ile belirtin.\n"
            "  - Zaten çalışan bir sunucuyu ölçmek için --url http://127.0.0.1:8080 kullanın.",
            file=sys.stderr,
        )
        sys.exit(2)

    model_path = str(Path(args.model).expanduser())
    if not Path(model_path).is_file():
        print(f"[HATA] Model dosyası bulunamadı: {model_path}", file=sys.stderr)
        sys.exit(2)

    extra_args = shlex.split(args.extra_args) if args.extra_args else []
    fa_style = _detect_flash_attn_style(llama_bin)

    idle_gpu = gpu.read() if gpu else None
    idle_ram = read_ram_snapshot()
    idle_vram = idle_gpu.vram_used if idle_gpu else None
    idle_gtt = idle_gpu.gtt_used if idle_gpu else None
    idle_ram_used = idle_ram.used if idle_ram else None

    results: list[BenchResult] = []
    active_server: LlamaServerManager | None = None

    def _cleanup_handler(signum: int, _frame: Any) -> None:
        print("\n[BİLGİ] Kesinti alındı, llama-server temizleniyor...", file=sys.stderr)
        if active_server is not None:
            active_server.stop()
        sys.exit(130)

    prev_sigint = signal.signal(signal.SIGINT, _cleanup_handler)
    prev_sigterm = signal.signal(signal.SIGTERM, _cleanup_handler)

    try:
        for kv_k, kv_v, kv_label in kv_specs:
            tier_stopped = False
            tier_baseline_gen: float | None = None

            for ctx in contexts:
                target_prompt = max(64, int(ctx * args.fill_ratio))
                res = BenchResult(
                    context=ctx,
                    kv_cache=kv_label,
                    target_prompt_tokens=target_prompt,
                    vram_total_bytes=gpu.vram_total if gpu else None,
                    kv_k=kv_k,
                    kv_v=kv_v,
                )

                if tier_stopped:
                    res.status = "SKIPPED"
                    res.note = "Önceki adımda eşik/hata"
                    results.append(res)
                    continue

                _log(args, f"→ Test ediliyor: ctx={ctx}, kv={kv_label} (hedef prompt ~{target_prompt} tok)...")
                _emit_event(args, "step_start", ctx=ctx, kv_cache=kv_label, target_prompt_tokens=target_prompt)

                server = LlamaServerManager(
                    binary=llama_bin,
                    model_path=model_path,
                    port=args.port,
                    ctx_size=ctx,
                    kv_k=kv_k,
                    kv_v=kv_v,
                    flash_attn=args.flash_attn,
                    flash_attn_style=fa_style,
                    gpu_layers=args.gpu_layers,
                    extra_args=extra_args,
                )
                active_server = server

                try:
                    ok, msg = server.start_and_wait(args.startup_timeout, gpu=gpu)
                    if not ok:
                        if msg.startswith("OOM:"):
                            res.status = "OOM"
                            res.note = msg[4:].strip()
                        elif msg.startswith("TIMEOUT:"):
                            res.status = "TIMEOUT"
                            res.note = msg[8:].strip()
                        else:
                            res.status = "ERROR"
                            res.note = msg
                        results.append(res)
                        tier_stopped = True
                        print(f"   ✗ {res.status}: {res.note}", flush=True)
                        continue

                    # Yükleme sonrası baz bellek
                    post_load_gpu = gpu.read() if gpu else None
                    if post_load_gpu is not None:
                        res.base_vram_bytes = post_load_gpu.vram_used
                        base_pct = (post_load_gpu.vram_used / post_load_gpu.vram_total) * 100.0
                        if base_pct >= args.vram_limit:
                            res.peak_vram_bytes = post_load_gpu.vram_used
                            res.vram_peak_pct = base_pct
                            if idle_gtt is not None and post_load_gpu.gtt_used is not None:
                                res.gtt_delta_bytes = post_load_gpu.gtt_used - idle_gtt
                            res.status = "LIMIT"
                            res.note = f"Yükleme VRAM %{base_pct:.1f} >= %{args.vram_limit:.0f}"
                            results.append(res)
                            tier_stopped = True
                            print(f"   ✗ {res.status}: {res.note}", flush=True)
                            continue

                    calibrator = TokenCalibrator(server.base_url)
                    calibrator.calibrate_if_possible()
                    prompt = calibrator.build_prompt(target_prompt)

                    sampler = MemorySampler(gpu=gpu, interval=args.sample_interval)
                    sampler.start()
                    metrics = run_chat_completion_stream(
                        base_url=server.base_url,
                        prompt=prompt,
                        max_tokens=args.max_tokens,
                        model_name=Path(model_path).name,
                        timeout=args.timeout,
                        send_cache_prompt_false=True,
                    )
                    peak = sampler.stop()

                    res.actual_prompt_tokens = metrics.prompt_tokens
                    res.generated_tokens = metrics.completion_tokens
                    res.prefill_tps = metrics.prefill_tps
                    res.gen_tps = metrics.gen_tps
                    res.ttft_sec = metrics.ttft_sec
                    res.total_sec = metrics.total_sec
                    res.timing_source = metrics.timing_source

                    if peak.peak_vram is not None and gpu is not None:
                        res.peak_vram_bytes = peak.peak_vram
                        res.vram_peak_pct = (peak.peak_vram / gpu.vram_total) * 100.0
                    if idle_gtt is not None and peak.peak_gtt is not None:
                        res.gtt_delta_bytes = peak.peak_gtt - idle_gtt
                    if idle_ram_used is not None and peak.peak_ram is not None:
                        res.ram_delta_bytes = peak.peak_ram - idle_ram_used
                    res.peak_temp_c = peak.peak_temp_c
                    res.peak_power_w = peak.peak_power_w

                    if metrics.error_message:
                        combined = metrics.error_message + "\n" + server.recent_logs(10)
                        if _looks_like_oom(combined):
                            res.status = "OOM"
                        elif metrics.error_message.startswith("TIMEOUT"):
                            res.status = "TIMEOUT"
                        else:
                            res.status = "ERROR"
                        res.note = metrics.error_message
                        tier_stopped = True
                    else:
                        if tier_baseline_gen is None and res.gen_tps is not None and res.gen_tps > 0:
                            tier_baseline_gen = res.gen_tps
                        tier_stopped = _evaluate_step_safety(
                            res=res,
                            vram_limit_pct=args.vram_limit,
                            gtt_spill_mb=args.gtt_spill_mb,
                            ram_spill_mb=args.ram_spill_mb,
                            gen_drop_pct=args.gen_drop_pct,
                            baseline_gen_tps=tier_baseline_gen,
                            stop_on_spill=not args.no_stop_on_spill,
                        )
                        _check_early_eos_note(res, args.max_tokens)

                    results.append(res)
                    _emit_event(args, "step_done", result=asdict(res))
                    mark = "✓" if res.status == "OK" else "✗"
                    _log(
                        args,
                        f"   {mark} {res.status} | Peak: {fmt_gb(res.peak_vram_bytes)} "
                        f"({f'{res.vram_peak_pct:.1f}%' if res.vram_peak_pct is not None else '-'}) | "
                        f"Prefill: {fmt_tps(res.prefill_tps)} | Gen: {fmt_tps(res.gen_tps)}",
                    )

                finally:
                    server.stop(gpu=gpu, idle_vram=idle_vram)
                    active_server = None
    finally:
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)

    return results


class ExternalRunner:
    """
    Harici endpoint ölçümlerinde kalibratör, boşta bellek referansı (GTT/RAM),
    baseline generation hızı ve warmup durumunu tüm adımlar boyunca korur.
    Hem normal tarama hem --find-max ikili araması bu sınıfı kullanır.
    """

    def __init__(self, args: argparse.Namespace, gpu: GpuDevice | None) -> None:
        self.args = args
        self.gpu = gpu
        self.base_url = args.url.rstrip("/")
        self.use_ollama = args.backend == "ollama" or (
            args.backend == "auto" and is_ollama_endpoint(self.base_url)
        )
        self.model_name = args.model_name or detect_endpoint_model_name(self.base_url) or "local-model"
        backend_label = (
            "Ollama native (/api/chat, num_ctx aktif)"
            if self.use_ollama
            else "OpenAI-uyumlu (/v1/chat/completions)"
        )
        _log(args, f"[Harici Endpoint] {self.base_url} | Backend: {backend_label} | Model: {self.model_name}")

        idle_gpu = gpu.read() if gpu else None
        idle_ram = read_ram_snapshot()
        self.base_vram = idle_gpu.vram_used if idle_gpu else None
        self.base_gtt = idle_gpu.gtt_used if idle_gpu else None
        self.base_ram = idle_ram.used if idle_ram else None

        self.calibrator = TokenCalibrator(self.base_url)
        if self.use_ollama:
            self.calibrator._tokenize_supported = False
        else:
            self.calibrator.calibrate_if_possible()

        self.baseline_gen: float | None = None
        self._warmed_up = False

    def warmup(self, ctx_hint: int) -> None:
        if self._warmed_up or getattr(self.args, "no_warmup", False):
            return
        self._warmed_up = True
        _log(self.args, "→ Warmup isteği gönderiliyor (soğuk kernel/yükleme etkisini ayırmak için)...")
        tiny_prompt = "Reply with the word ready."
        try:
            if self.use_ollama:
                run_ollama_chat_stream(
                    base_url=self.base_url,
                    prompt=tiny_prompt,
                    ctx_size=max(2048, min(ctx_hint, 4096)),
                    max_tokens=8,
                    model_name=self.model_name,
                    timeout=min(float(self.args.timeout), 90.0),
                    no_think=getattr(self.args, "no_think", False),
                )
            else:
                run_chat_completion_stream(
                    base_url=self.base_url,
                    prompt=tiny_prompt,
                    max_tokens=8,
                    model_name=self.model_name,
                    timeout=min(float(self.args.timeout), 90.0),
                    api_key=self.args.api_key,
                    send_cache_prompt_false=False,
                )
        except Exception:
            pass

    def run_step(self, ctx: int) -> tuple[BenchResult, bool]:
        args = self.args
        kv_lbl = args.kv_label if args.kv_label != "server" else ("ollama" if self.use_ollama else "server")
        target_prompt = max(64, int(ctx * args.fill_ratio))
        res = BenchResult(
            context=ctx,
            kv_cache=kv_lbl,
            target_prompt_tokens=target_prompt,
            base_vram_bytes=self.base_vram,
            vram_total_bytes=self.gpu.vram_total if self.gpu else None,
        )

        _log(args, f"→ Test ediliyor: ctx={ctx} (hedef prompt ~{target_prompt} tok)...")
        _emit_event(args, "step_start", ctx=ctx, kv_cache=kv_lbl, target_prompt_tokens=target_prompt)
        prompt = self.calibrator.build_prompt(target_prompt)

        sampler = MemorySampler(gpu=self.gpu, interval=args.sample_interval)
        sampler.start()
        if self.use_ollama:
            metrics = run_ollama_chat_stream(
                base_url=self.base_url,
                prompt=prompt,
                ctx_size=ctx,
                max_tokens=args.max_tokens,
                model_name=self.model_name,
                timeout=args.timeout,
                no_think=getattr(args, "no_think", False),
            )
        else:
            metrics = run_chat_completion_stream(
                base_url=self.base_url,
                prompt=prompt,
                max_tokens=args.max_tokens,
                model_name=self.model_name,
                timeout=args.timeout,
                api_key=args.api_key,
                send_cache_prompt_false=False,
            )
        peak = sampler.stop()

        res.actual_prompt_tokens = metrics.prompt_tokens
        res.generated_tokens = metrics.completion_tokens
        res.prefill_tps = metrics.prefill_tps
        res.gen_tps = metrics.gen_tps
        res.ttft_sec = metrics.ttft_sec
        res.total_sec = metrics.total_sec
        res.timing_source = metrics.timing_source

        if metrics.prompt_tokens:
            self.calibrator.update_from_observation(prompt, metrics.prompt_tokens)

        if self.use_ollama and peak.end_vram is not None:
            res.base_vram_bytes = peak.end_vram
        if peak.peak_vram is not None and self.gpu is not None:
            res.peak_vram_bytes = peak.peak_vram
            res.vram_peak_pct = (peak.peak_vram / self.gpu.vram_total) * 100.0
        if self.base_gtt is not None and peak.peak_gtt is not None:
            res.gtt_delta_bytes = peak.peak_gtt - self.base_gtt
        if self.base_ram is not None and peak.peak_ram is not None:
            res.ram_delta_bytes = peak.peak_ram - self.base_ram
        res.peak_temp_c = peak.peak_temp_c
        res.peak_power_w = peak.peak_power_w

        if self.use_ollama and not metrics.error_message:
            for loaded in query_ollama_ps(self.base_url, timeout=2.5):
                if loaded["name"] == self.model_name or self.model_name in loaded["name"]:
                    res.gpu_split_pct = loaded["gpu_pct"]
                    if loaded.get("context_length") is not None:
                        try:
                            res.reported_context_length = int(loaded["context_length"])
                        except (TypeError, ValueError):
                            pass
                    break

        stopped = False
        if metrics.error_message:
            if _looks_like_oom(metrics.error_message):
                res.status = "OOM"
            elif metrics.error_message.startswith("TIMEOUT"):
                res.status = "TIMEOUT"
            else:
                res.status = "ERROR"
            res.note = metrics.error_message
            stopped = True
        else:
            if self.baseline_gen is None and res.gen_tps is not None and res.gen_tps > 0:
                self.baseline_gen = res.gen_tps
            stopped = _evaluate_step_safety(
                res=res,
                vram_limit_pct=args.vram_limit,
                gtt_spill_mb=args.gtt_spill_mb,
                ram_spill_mb=args.ram_spill_mb,
                gen_drop_pct=args.gen_drop_pct,
                baseline_gen_tps=self.baseline_gen,
                stop_on_spill=not args.no_stop_on_spill,
            )
            # 1) Ollama sessiz CPU/GPU katman bölünmesi tespiti
            if res.status == "OK" and res.gpu_split_pct is not None and res.gpu_split_pct < 98.0:
                res.status = "CPU_SPLIT"
                res.note = f"Ollama %{res.gpu_split_pct:.0f} GPU / %{100.0 - res.gpu_split_pct:.0f} CPU"
                stopped = not args.no_stop_on_spill
            # 2) Ollama sessiz bağlam tavanı (context clamping) tespiti
            if (
                res.status == "OK"
                and res.reported_context_length is not None
                and 0 < res.reported_context_length < ctx
            ):
                res.status = "CAPPED"
                res.note = f"Sunucu bağlamı {res.reported_context_length} ile sınırladı (istenen: {ctx})"
                stopped = True
            # 3) Sessiz prompt kırpma (truncation) tespiti
            if (
                res.status == "OK"
                and target_prompt >= 1000
                and res.actual_prompt_tokens is not None
                and res.actual_prompt_tokens < int(target_prompt * 0.65)
            ):
                res.status = "TRUNCATED"
                res.note = f"Sunucu promptu kırptı ({res.actual_prompt_tokens} < {target_prompt})"
                stopped = True

            _check_early_eos_note(res, args.max_tokens)

        _emit_event(args, "step_done", result=asdict(res))
        mark = "✓" if res.status == "OK" else "✗"
        _log(
            args,
            f"   {mark} {res.status} | Peak: {fmt_gb(res.peak_vram_bytes)} "
            f"({f'{res.vram_peak_pct:.1f}%' if res.vram_peak_pct is not None else '-'}) | "
            f"Prefill: {fmt_tps(res.prefill_tps)} | Gen: {fmt_tps(res.gen_tps)}"
            + (f" | {res.note}" if res.note and res.status != "OK" else ""),
        )
        return res, stopped


def run_external_mode(
    args: argparse.Namespace,
    gpu: GpuDevice | None,
    contexts: list[int],
) -> list[BenchResult]:
    runner = ExternalRunner(args, gpu)
    if contexts:
        runner.warmup(contexts[0])

    results: list[BenchResult] = []
    stopped = False
    kv_lbl = args.kv_label if args.kv_label != "server" else ("ollama" if runner.use_ollama else "server")

    for ctx in contexts:
        if stopped:
            res = BenchResult(
                context=ctx,
                kv_cache=kv_lbl,
                target_prompt_tokens=max(64, int(ctx * args.fill_ratio)),
                base_vram_bytes=runner.base_vram,
                vram_total_bytes=gpu.vram_total if gpu else None,
                status="SKIPPED",
                note="Önceki adımda eşik/hata",
            )
            results.append(res)
            _emit_event(args, "step_done", result=asdict(res))
            continue

        res, stopped = runner.run_step(ctx)
        results.append(res)

    return results


# =============================================================================
# CLI
# =============================================================================


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="vramfit (bench.py)",
        description="Yerel LLM bağlam (context) ve KV-cache canlı VRAM/hız profilleme aracı.",
    )
    mode = p.add_mutually_exclusive_group()
    mode.add_argument(
        "--model",
        type=str,
        default=None,
        help="Yönetilen Mod: GGUF model yolu. Her (KV-Cache x Context) için llama-server otomatik başlatılır.",
    )
    mode.add_argument(
        "--url",
        type=str,
        default=None,
        help=f"Harici Endpoint Modu: OpenAI-uyumlu sunucu adresi (ör. {DEFAULT_ENDPOINT}).",
    )
    p.add_argument(
        "--probe",
        action="store_true",
        help="Test koşmadan yalnızca algılanan GPU, VRAM/GTT ve sistem RAM bilgilerini yazdır.",
    )
    p.add_argument(
        "--ctx",
        type=str,
        default=None,
        help="Virgülle ayrılmış context boyutları (ör. 4096,8192,16384,32768). Boşsa GPU VRAM'e göre otomatik seçilir.",
    )
    p.add_argument(
        "--kv",
        type=str,
        default=",".join(DEFAULT_KV_CACHE_TYPES),
        help="Yönetilen modda denenecek KV-cache tipleri (ör. f16,q8_0,q4_0 veya q8_0/q4_0).",
    )
    p.add_argument(
        "--kv-label",
        type=str,
        default="server",
        help="Harici endpoint modunda tabloda görünecek KV-cache etiketi (varsayılan: server).",
    )
    p.add_argument(
        "--flash-attn",
        type=str,
        default=DEFAULT_FLASH_ATTN,
        choices=["on", "off", "auto", "none"],
        help=f"Yönetilen modda llama-server Flash Attention ayarı (varsayılan: {DEFAULT_FLASH_ATTN}).",
    )
    p.add_argument(
        "--gpu-layers",
        type=int,
        default=DEFAULT_GPU_LAYERS,
        help=f"Yönetilen modda -ngl değeri (varsayılan: {DEFAULT_GPU_LAYERS}).",
    )
    p.add_argument(
        "--llama-server",
        type=str,
        default=DEFAULT_LLAMA_SERVER_BIN,
        help=f"llama-server ikili dosyası yolu veya adı (varsayılan: {DEFAULT_LLAMA_SERVER_BIN}).",
    )
    p.add_argument(
        "--port",
        type=int,
        default=DEFAULT_MANAGED_PORT,
        help=f"Yönetilen modda llama-server portu (varsayılan: {DEFAULT_MANAGED_PORT}).",
    )
    p.add_argument(
        "--extra-args",
        type=str,
        default="",
        help="Yönetilen modda llama-server'a eklenecek ek argümanlar (ör. '--ubatch-size 512').",
    )
    p.add_argument(
        "--model-name",
        type=str,
        default=None,
        help="Harici endpoint modunda gönderilecek model adı (boşsa /v1/models'ten okunur).",
    )
    p.add_argument(
        "--backend",
        type=str,
        default="auto",
        choices=["auto", "openai", "ollama"],
        help="Harici endpoint protokolü (auto: Ollama'yı /api/version ile otomatik algılayıp num_ctx kullanır).",
    )
    p.add_argument(
        "--api-key",
        type=str,
        default=None,
        help="Harici endpoint gerektiriyorsa Bearer API anahtarı.",
    )
    p.add_argument(
        "--fill-ratio",
        type=float,
        default=DEFAULT_FILL_RATIO,
        help=f"Context'in doldurulacak oranı (varsayılan: {DEFAULT_FILL_RATIO}).",
    )
    p.add_argument(
        "--max-tokens",
        type=int,
        default=DEFAULT_MAX_TOKENS,
        help=f"Her adımda üretilecek token sayısı (varsayılan: {DEFAULT_MAX_TOKENS}).",
    )
    p.add_argument(
        "--vram-limit",
        type=float,
        default=DEFAULT_VRAM_LIMIT_PCT,
        help=f"VRAM güvenlik eşiği %% (varsayılan: {DEFAULT_VRAM_LIMIT_PCT}).",
    )
    p.add_argument(
        "--gtt-spill-mb",
        type=float,
        default=DEFAULT_GTT_SPILL_MB,
        help=f"AMD GTT taşma eşiği MiB (varsayılan: {DEFAULT_GTT_SPILL_MB}).",
    )
    p.add_argument(
        "--ram-spill-mb",
        type=float,
        default=DEFAULT_RAM_SPILL_MB,
        help=f"Sistem RAM taşma eşiği MiB (varsayılan: {DEFAULT_RAM_SPILL_MB}).",
    )
    p.add_argument(
        "--gen-drop-pct",
        type=float,
        default=DEFAULT_GEN_DROP_PCT,
        help=f"Hız uçurumu tespiti için generation %% düşüş eşiği (varsayılan: {DEFAULT_GEN_DROP_PCT}).",
    )
    p.add_argument(
        "--no-stop-on-spill",
        action="store_true",
        help="SPILL algılandığında daha büyük context'leri durdurma, devam et.",
    )
    p.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SEC,
        help=f"İstek zaman aşımı saniye (varsayılan: {DEFAULT_TIMEOUT_SEC}).",
    )
    p.add_argument(
        "--startup-timeout",
        type=float,
        default=DEFAULT_STARTUP_TIMEOUT_SEC,
        help=f"llama-server başlangıç zaman aşımı saniye (varsayılan: {DEFAULT_STARTUP_TIMEOUT_SEC}).",
    )
    p.add_argument(
        "--sample-interval",
        type=float,
        default=DEFAULT_SAMPLE_INTERVAL_SEC,
        help=f"Peak VRAM örnekleme aralığı saniye (varsayılan: {DEFAULT_SAMPLE_INTERVAL_SEC}).",
    )
    p.add_argument(
        "--gpu",
        type=str,
        default=None,
        help="Belirli GPU seçimi (ör. amd:card1, nvidia:0, 7900, 3060). Varsayılan: en yüksek VRAM'li GPU.",
    )
    p.add_argument(
        "--json",
        dest="json_out",
        type=str,
        default=None,
        help="Sonuçları JSON dosyasına kaydet.",
    )
    p.add_argument(
        "--markdown",
        "--md",
        dest="markdown_out",
        nargs="?",
        const="-",
        default=None,
        help="Reddit/GitHub'a doğrudan yapıştırılabilir Markdown raporu üret (dosya yolu verilebilir, boşsa ekrana basar).",
    )
    p.add_argument(
        "--markdown-from",
        type=str,
        default=None,
        help="Mevcut bir JSON raporunu paylaşılabilir Markdown formatına çevirip yazdır.",
    )
    p.add_argument(
        "--compare",
        nargs=2,
        metavar=("RAPOR_A", "RAPOR_B"),
        default=None,
        help="İki JSON raporunu yan yana kıyasla (ör. f16 vs q8_0 veya 7900 XT vs 3060 Mobile).",
    )
    p.add_argument(
        "--summary",
        nargs="?",
        const=".",
        default=None,
        metavar="KLASOR",
        help="Klasördeki tüm vramfit JSON raporlarını tek bir donanım-model özet tablosunda topla.",
    )
    p.add_argument(
        "--find-max",
        action="store_true",
        help="İkili arama (binary search) ile taşmadan sığan tam maksimum bağlamı (context) bul.",
    )
    p.add_argument(
        "--min-ctx",
        type=int,
        default=2048,
        help="--find-max alt sınırı (varsayılan: 2048).",
    )
    p.add_argument(
        "--max-ctx",
        type=int,
        default=65536,
        help="--find-max üst sınırı (varsayılan: 65536).",
    )
    p.add_argument(
        "--ctx-step",
        type=int,
        default=1024,
        help="--find-max hassasiyet adımı (varsayılan: 1024 token).",
    )
    p.add_argument(
        "--no-warmup",
        action="store_true",
        help="İlk ölçümden önce yapılan kısa warmup isteğini atla.",
    )
    p.add_argument(
        "--no-think",
        action="store_true",
        help="Ollama thinking modellerinde (ör. qwen3) think:false gönder.",
    )
    p.add_argument(
        "--jsonl-events",
        action="store_true",
        help="HUD ve otomasyon araçları için stdout'a makine-okunur JSONL olay akışı bas.",
    )
    return p


def format_markdown_report(payload: dict[str, Any]) -> str:
    """JSON rapor sözlüğünden Reddit / GitHub'a doğrudan yapıştırılabilir Markdown tablosu üretir."""
    gpu = payload.get("gpu") or {}
    gpu_name = gpu.get("name") or "Bilinmeyen GPU"
    vram_total = gpu.get("vram_total_bytes")
    vram_str = f"{vram_total / GIB:.1f} GB" if vram_total else "N/A"
    model = payload.get("model") or "local-model"
    mode = payload.get("mode") or "external"
    os_str = payload.get("os") or f"{platform.system()} {platform.release()}"
    is_amd = gpu.get("vendor") == "amd"
    delta_col = "GTT Δ" if is_amd else "RAM Δ"

    lines = [
        f"### `vramfit` Benchmark — `{model}`",
        "",
        f"- **GPU:** {gpu_name} ({vram_str} VRAM)",
        f"- **OS / Mode:** {os_str} · `{mode}`",
    ]
    cfg = payload.get("config") or {}
    if cfg.get("vram_limit_pct"):
        lines.append(
            f"- **Params:** fill={cfg.get('fill_ratio', DEFAULT_FILL_RATIO):.0%}, "
            f"max_tokens={cfg.get('max_tokens', DEFAULT_MAX_TOKENS)}, "
            f"vram_limit={cfg.get('vram_limit_pct', DEFAULT_VRAM_LIMIT_PCT):.0f}%"
        )
    lines.append("")
    lines.append(f"| Context | KV-Cache | Prompt | Peak VRAM | VRAM % | {delta_col} | Prefill | Gen | Status |")
    lines.append("|---:|---|---:|---:|---:|---:|---:|---:|---|")

    sw = payload.get("sweet_spot") or {}
    for r in payload.get("results") or []:
        is_sweet = (
            sw
            and r.get("status") == "OK"
            and r.get("context") == sw.get("context")
            and r.get("kv_cache") == sw.get("kv_cache")
        )
        delta_val = r.get("gtt_delta_bytes") if is_amd else r.get("ram_delta_bytes")
        st = "**OK ★**" if is_sweet else f"`{r.get('status', '-')}`"
        prompt_s = str(r["actual_prompt_tokens"]) if r.get("actual_prompt_tokens") is not None else f"~{r.get('target_prompt_tokens', '-')}"
        pct_s = f"{r['vram_peak_pct']:.1f}%" if r.get("vram_peak_pct") is not None else "-"
        lines.append(
            f"| {r['context']} | `{r.get('kv_cache', '-')}` | {prompt_s} | "
            f"{fmt_gb(r.get('peak_vram_bytes'))} | {pct_s} | {fmt_delta_gb(delta_val)} | "
            f"{fmt_tps(r.get('prefill_tps'))} | {fmt_tps(r.get('gen_tps'))} | {st} |"
        )

    lines.append("")
    if sw:
        lines.append(
            f"**★ Sweet Spot:** `ctx={sw['context']}`, `kv={sw.get('kv_cache')}` "
            f"— Peak **{fmt_gb(sw.get('peak_vram_bytes'))}**, "
            f"Prefill **{fmt_tps(sw.get('prefill_tps'))}**, Gen **{fmt_tps(sw.get('gen_tps'))}**"
        )
    mx = payload.get("max_safe")
    if mx and sw and mx.get("context") != sw.get("context"):
        lines.append(
            f"**◆ Max Safe Context:** `ctx={mx['context']}` "
            f"— Peak **{fmt_gb(mx.get('peak_vram_bytes'))}**, Gen **{fmt_tps(mx.get('gen_tps'))}**"
        )
    lines.append("")
    lines.append(f"*Measured with [vramfit](https://github.com/YunusEmreKahraman04/VRAMFIT) v{payload.get('vramfit_version', VRAMFIT_VERSION)}*")
    return "\n".join(lines)


def run_summary_reports(directory: str) -> int:
    root = Path(directory).expanduser()
    if not root.is_dir():
        print(f"[HATA] Klasör bulunamadı: {root}", file=sys.stderr)
        return 2

    files = sorted(root.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)
    entries: list[list[str]] = []
    for p in files:
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if "results" not in d:
                continue
        except Exception:
            continue
        gpu_name = (d.get("gpu") or {}).get("name") or "-"
        m = re.search(r"\[([^\]]+)\]", gpu_name)
        if m:
            gpu_short = m.group(1).split("/")[0].strip()
        else:
            gpu_short = gpu_name[:24]
        sw = d.get("sweet_spot") or {}
        mx = d.get("max_safe") or {}
        entries.append(
            [
                p.name,
                gpu_short,
                str(d.get("model") or p.stem),
                str(sw.get("kv_cache") or "-"),
                str(sw.get("context") or "-"),
                str(mx.get("context") or "-"),
                fmt_gb(sw.get("peak_vram_bytes")),
                fmt_tps(sw.get("prefill_tps")),
                fmt_tps(sw.get("gen_tps")),
            ]
        )

    if not entries:
        print(f"[BİLGİ] {root} içinde vramfit JSON raporu bulunamadı.")
        return 0

    headers = ["Dosya", "GPU", "Model", "KV", "Sweet Ctx", "Maks Ctx", "Peak VRAM", "Prefill", "Gen"]
    widths = [len(h) for h in headers]
    for row in entries:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def fmt_row(cells: list[str]) -> str:
        return "  ".join(
            cell.rjust(widths[i]) if i >= 4 else cell.ljust(widths[i])
            for i, cell in enumerate(cells)
        )

    sep = "-" * len(fmt_row(headers))
    print(f"\nvramfit — Rapor Özeti ({root.resolve()})")
    print(sep)
    print(fmt_row(headers))
    print(sep)
    for row in entries:
        print(fmt_row(row))
    print(sep)
    return 0


def run_find_max_external(args: argparse.Namespace, gpu: GpuDevice | None) -> list[BenchResult]:
    """
    İkili arama (binary search) ile taşmadan/kırpılmadan/kilitlenmeden sığan
    maksimum context'i tek bir ExternalRunner oturumu üzerinde bulur.
    """
    step = max(256, int(args.ctx_step))
    lo = max(512, (args.min_ctx // step) * step)
    hi = max(lo, (args.max_ctx // step) * step)
    _log(args, f"[--find-max] İkili arama başlatılıyor: {lo} .. {hi} (adım: {step} token)")

    runner = ExternalRunner(args, gpu)
    runner.warmup(lo)

    tested: dict[int, BenchResult] = {}
    best_ok: int | None = None

    def probe(ctx_val: int) -> BenchResult:
        if ctx_val in tested:
            return tested[ctx_val]
        r, _stopped = runner.run_step(ctx_val)
        tested[ctx_val] = r
        return r

    # Önce alt sınırı doğrula
    r_lo = probe(lo)
    if r_lo.status != "OK":
        return [r_lo]
    best_ok = lo

    # Üst sınır zaten sığıyorsa doğrudan bitti
    r_hi = probe(hi)
    if r_hi.status == "OK":
        return [tested[k] for k in sorted(tested.keys())]

    # Binary search: best_ok (OK) ile hi (FAIL) arasını daralt
    cur_lo = best_ok
    cur_hi = hi
    while cur_hi - cur_lo > step:
        mid = ((cur_lo + cur_hi) // 2 // step) * step
        if mid <= cur_lo:
            mid = cur_lo + step
        if mid >= cur_hi:
            break
        r_mid = probe(mid)
        if r_mid.status == "OK":
            cur_lo = mid
            best_ok = mid
        else:
            cur_hi = mid

    _log(args, f"[--find-max] Bulunan maksimum güvenli context: {best_ok} (±{step} tok)")
    return [tested[k] for k in sorted(tested.keys())]


def run_compare_reports(path_a: str, path_b: str) -> int:
    pa, pb = Path(path_a), Path(path_b)
    for p in (pa, pb):
        if not p.is_file():
            print(f"[HATA] JSON raporu bulunamadı: {p}", file=sys.stderr)
            return 2

    da = json.loads(pa.read_text(encoding="utf-8"))
    db = json.loads(pb.read_text(encoding="utf-8"))

    def label_for(path: Path, data: dict[str, Any]) -> str:
        gpu = (data.get("gpu") or {}).get("name") or "GPU?"
        model = data.get("model") or path.stem
        return f"{path.name} ({model} | {gpu})"

    print("=" * 92)
    print("vramfit — Rapor Kıyaslama")
    print("=" * 92)
    print(f"A : {label_for(pa, da)}")
    print(f"B : {label_for(pb, db)}")
    print("-" * 92)

    res_a = da.get("results") or []
    res_b = db.get("results") or []
    kvs_a = {r.get("kv_cache") for r in res_a}
    kvs_b = {r.get("kv_cache") for r in res_b}
    pair_by_ctx_only = len(kvs_a) <= 1 and len(kvs_b) <= 1

    def make_key(r: dict[str, Any]) -> tuple[Any, ...]:
        return (int(r["context"]),) if pair_by_ctx_only else (int(r["context"]), str(r.get("kv_cache", "")))

    map_a = {make_key(r): r for r in res_a}
    map_b = {make_key(r): r for r in res_b}
    all_keys = sorted(set(map_a.keys()) | set(map_b.keys()))

    headers = [
        "Context" if pair_by_ctx_only else "Ctx / KV",
        "A Peak",
        "B Peak",
        "Δ VRAM",
        "A Prefill",
        "B Prefill",
        "A Gen",
        "B Gen",
        "Δ Gen %",
        "Durum (A → B)",
    ]
    rows: list[list[str]] = []
    for key in all_keys:
        ra = map_a.get(key)
        rb = map_b.get(key)
        va = ra.get("peak_vram_bytes") if ra else None
        vb = rb.get("peak_vram_bytes") if rb else None
        dv = (vb - va) if (va is not None and vb is not None) else None
        ga = ra.get("gen_tps") if ra else None
        gb = rb.get("gen_tps") if rb else None
        dg = f"{((gb - ga) / ga) * 100.0:+.1f}%" if (ga and gb) else "-"
        sa = ra.get("status", "-") if ra else "-"
        sb = rb.get("status", "-") if rb else "-"
        key_label = str(key[0]) if pair_by_ctx_only else f"{key[0]} ({key[1]})"
        rows.append(
            [
                key_label,
                fmt_gb(va),
                fmt_gb(vb),
                fmt_delta_gb(dv),
                fmt_tps(ra.get("prefill_tps") if ra else None),
                fmt_tps(rb.get("prefill_tps") if rb else None),
                fmt_tps(ga),
                fmt_tps(gb),
                dg,
                f"{sa} → {sb}",
            ]
        )

    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def fmt_row(cells: list[str]) -> str:
        return "  ".join(
            cell.rjust(widths[i]) if i < len(cells) - 1 else cell.ljust(widths[i])
            for i, cell in enumerate(cells)
        )

    sep = "-" * len(fmt_row(headers))
    print(fmt_row(headers))
    print(sep)
    for row in rows:
        print(fmt_row(row))
    print(sep)

    for tag, d in (("A", da), ("B", db)):
        sw = d.get("sweet_spot")
        if sw:
            print(
                f"★ {tag} Sweet Spot: ctx={sw['context']}, kv={sw['kv_cache']} "
                f"(Peak {fmt_gb(sw.get('peak_vram_bytes'))}, Gen {fmt_tps(sw.get('gen_tps'))})"
            )
    return 0


def print_hardware_banner(gpus: list[GpuDevice], selected: GpuDevice | None, ram: RamSnapshot | None, vram_limit: float) -> None:
    print("=" * 78)
    print(f"vramfit v{VRAMFIT_VERSION} — Yerel LLM Bağlam ve KV-Cache Profilleme Aracı")
    print("=" * 78)
    if selected is not None:
        snap = selected.read()
        used_str = fmt_gb(snap.vram_used) if snap else "-"
        gtt_str = f" | GTT: {fmt_gb(snap.gtt_used)}" if (snap and snap.gtt_used is not None) else ""
        sens_parts = []
        if snap and snap.temp_c is not None:
            sens_parts.append(f"{snap.temp_c:.0f}°C")
        if snap and snap.power_w is not None:
            sens_parts.append(f"{snap.power_w:.0f}W")
        if snap and snap.gpu_util_pct is not None:
            sens_parts.append(f"GPU %{snap.gpu_util_pct:.0f}")
        sens_str = f" | {' · '.join(sens_parts)}" if sens_parts else ""
        limit_gb = (selected.vram_total * (vram_limit / 100.0)) / GIB
        print(
            f"GPU      : {selected.name} [{selected.id}] "
            f"({fmt_gb(selected.vram_total)} VRAM, boşta: {used_str}{gtt_str}{sens_str})"
        )
        print(f"Eşik     : %{vram_limit:.0f} ({limit_gb:.2f} GB)")
        if len(gpus) > 1:
            others = ", ".join(f"{g.id} ({fmt_gb(g.vram_total)})" for g in gpus if g.id != selected.id)
            print(f"Diğer GPU: {others}")
    else:
        print("GPU      : Desteklenen VRAM sensörü bulunamadı (yalnızca RAM ve hız ölçülecek)")

    if ram is not None:
        print(f"RAM      : {fmt_gb(ram.total)} toplam | {fmt_gb(ram.used)} kullanımda | {fmt_gb(ram.available)} müsait")
    print("-" * 78)


def main() -> int:
    parser = build_arg_parser()
    args = parser.parse_args()

    if args.compare:
        return run_compare_reports(args.compare[0], args.compare[1])

    if args.summary is not None:
        return run_summary_reports(args.summary)

    if args.markdown_from:
        p_in = Path(args.markdown_from)
        if not p_in.is_file():
            print(f"[HATA] JSON raporu bulunamadı: {p_in}", file=sys.stderr)
            return 2
        data = json.loads(p_in.read_text(encoding="utf-8"))
        print(format_markdown_report(data))
        return 0

    gpus = discover_gpus()
    try:
        gpu = select_gpu(gpus, args.gpu)
    except ValueError as exc:
        print(f"[HATA] {exc}", file=sys.stderr)
        return 2

    ram = read_ram_snapshot()
    if not args.jsonl_events:
        print_hardware_banner(gpus, gpu, ram, args.vram_limit)

    if args.probe:
        if gpus:
            print("Algılanan tüm GPU'lar:")
            for i, g in enumerate(gpus):
                snap = g.read()
                vram_u = fmt_gb(snap.vram_used) if snap else "-"
                gtt_u = fmt_gb(snap.gtt_used) if (snap and snap.gtt_used is not None) else "N/A"
                mark = "  <-- seçili" if (gpu and g.id == gpu.id) else ""
                print(
                    f"  [{i}] {g.id:10s} | {g.name} | "
                    f"VRAM: {vram_u} / {fmt_gb(g.vram_total)} | GTT: {gtt_u}{mark}"
                )
        print(f"Önerilen varsayılan context listesi: {auto_contexts_for_gpu(gpu)}")
        return 0

    if not args.model and not args.url:
        args.url = DEFAULT_ENDPOINT
        print(
            f"[BİLGİ] --model veya --url belirtilmedi; varsayılan harici endpoint ({args.url}) kullanılıyor.\n"
            "        Tam (Context x KV-Cache) taraması için: python3 bench.py --model /yol/model.gguf",
            flush=True,
        )

    if args.ctx:
        contexts = sorted({int(x.strip()) for x in args.ctx.split(",") if x.strip()})
    elif DEFAULT_CONTEXTS is not None:
        contexts = list(DEFAULT_CONTEXTS)
    else:
        contexts = auto_contexts_for_gpu(gpu)

    if not (0.05 <= args.fill_ratio <= 0.95):
        print("[HATA] --fill-ratio 0.05 ile 0.95 arasında olmalıdır.", file=sys.stderr)
        return 2

    if args.find_max:
        if args.model:
            print("[UYARI] --find-max şu an harici endpoint (--url) modunda desteklenir; normal taramaya geçiliyor.", file=sys.stderr)
            kv_specs = [parse_kv_spec(s) for s in args.kv.split(",") if s.strip()]
            results = run_managed_mode(args, gpu, contexts, kv_specs)
        else:
            results = run_find_max_external(args, gpu)
    elif args.model:
        kv_specs = [parse_kv_spec(s) for s in args.kv.split(",") if s.strip()]
        results = run_managed_mode(args, gpu, contexts, kv_specs)
    else:
        results = run_external_mode(args, gpu, contexts)

    sweet_spot, max_safe = pick_recommendations(results)
    use_gtt_col = bool(gpu and gpu.vendor == "amd")
    if not args.jsonl_events:
        print_table(results, use_gtt_col=use_gtt_col, sweet_spot=sweet_spot)

        # Özet ve eyleme dönüştürülebilir öneri
        if sweet_spot is not None:
            print(
                f"★ Sweet Spot         : ctx={sweet_spot.context}, kv={sweet_spot.kv_cache} "
                f"(Peak {fmt_gb(sweet_spot.peak_vram_bytes)}, Prefill {fmt_tps(sweet_spot.prefill_tps)}, Gen {fmt_tps(sweet_spot.gen_tps)})"
            )
        if max_safe is not None and max_safe is not sweet_spot:
            print(
                f"◆ Maks Güvenli Bağlam: ctx={max_safe.context}, kv={max_safe.kv_cache} "
                f"(Peak {fmt_gb(max_safe.peak_vram_bytes)}, Gen {fmt_tps(max_safe.gen_tps)})"
            )
        if sweet_spot is None:
            print("[UYARI] Güvenlik eşiği altında tamamlanan başarılı test bulunamadı.")

        if args.model and sweet_spot is not None and sweet_spot.kv_k and sweet_spot.kv_v:
            fa_part = f" -fa {args.flash_attn}" if args.flash_attn != "none" else ""
            extra_part = f" {args.extra_args}" if args.extra_args else ""
            print("\nÖnerilen llama-server komutu:")
            print(
                f"  {args.llama_server} -m {shlex.quote(args.model)} "
                f"-c {sweet_spot.context} -np 1 -ngl {args.gpu_layers} "
                f"-ctk {sweet_spot.kv_k} -ctv {sweet_spot.kv_v}{fa_part}{extra_part}"
            )

    payload = {
        "vramfit_version": VRAMFIT_VERSION,
        "os": f"{platform.system()} {platform.release()}",
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "mode": "managed" if args.model else "external",
        "model": Path(args.model).name if args.model else (args.model_name or detect_endpoint_model_name(args.url) or "local-model"),
        "gpu": {
            "id": gpu.id,
            "vendor": gpu.vendor,
            "name": gpu.name,
            "vram_total_bytes": gpu.vram_total,
        }
        if gpu
        else None,
        "ram_total_bytes": ram.total if ram else None,
        "config": {
            "contexts": [r.context for r in results] if args.find_max else contexts,
            "fill_ratio": args.fill_ratio,
            "max_tokens": args.max_tokens,
            "vram_limit_pct": args.vram_limit,
            "gtt_spill_mb": args.gtt_spill_mb,
            "ram_spill_mb": args.ram_spill_mb,
        },
        "sweet_spot": asdict(sweet_spot) if sweet_spot else None,
        "max_safe": asdict(max_safe) if max_safe else None,
        "results": [asdict(r) for r in results],
    }

    if args.json_out:
        out_path = Path(args.json_out)
        out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        _log(args, f"\n[BİLGİ] JSON raporu kaydedildi: {out_path}")

    _emit_event(
        args,
        "summary",
        sweet_spot=payload["sweet_spot"],
        max_safe=payload["max_safe"],
        report_path=str(args.json_out) if args.json_out else None,
    )

    if args.markdown_out:
        md_text = format_markdown_report(payload)
        if args.markdown_out == "-":
            if not args.jsonl_events:
                print("\n" + md_text)
        else:
            md_path = Path(args.markdown_out)
            md_path.write_text(md_text + "\n", encoding="utf-8")
            _log(args, f"[BİLGİ] Markdown raporu kaydedildi: {md_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
