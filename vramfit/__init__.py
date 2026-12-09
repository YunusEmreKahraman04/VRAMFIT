"""vramfit — Live VRAM, KV-Cache, Context & Throughput Profiler for Local LLMs."""

from __future__ import annotations

import sys

__version__ = "1.0.1"
REPO_URL = "https://github.com/YunusEmreKahraman04/VRAMFIT"

MIB = 1024 * 1024
GIB = 1024 * 1024 * 1024

# Editable defaults
DEFAULT_ENDPOINT = "http://127.0.0.1:8080"
DEFAULT_LLAMA_SERVER_BIN = "llama-server"
DEFAULT_MANAGED_PORT = 0  # 0 => auto-select a free ephemeral local port

DEFAULT_CONTEXTS: list[int] | None = None
DEFAULT_KV_CACHE_TYPES = ["f16", "q8_0", "q4_0"]
DEFAULT_FLASH_ATTN = "on"
DEFAULT_GPU_LAYERS = 999

DEFAULT_FILL_RATIO = 0.75
DEFAULT_MAX_TOKENS = 128
DEFAULT_VRAM_LIMIT_PCT = 92.0
DEFAULT_GTT_SPILL_MB = 512.0
DEFAULT_RAM_SPILL_MB = 1024.0
DEFAULT_GEN_DROP_PCT = 45.0
DEFAULT_TIMEOUT_SEC = 300
DEFAULT_STARTUP_TIMEOUT_SEC = 180
DEFAULT_SAMPLE_INTERVAL_SEC = 0.05


def configure_stdio_utf8() -> None:
    """Prevent UnicodeEncodeError on Windows legacy/piped consoles (cp1252/cp1254/cp857)."""
    for stream in (sys.stdout, sys.stderr):
        if stream is None or not hasattr(stream, "reconfigure"):
            continue
        try:
            enc = (getattr(stream, "encoding", "") or "").lower().replace("_", "-")
            if enc != "utf-8":
                stream.reconfigure(encoding="utf-8", errors="replace")
            else:
                stream.reconfigure(errors="replace")
        except (OSError, ValueError, AttributeError):
            pass
