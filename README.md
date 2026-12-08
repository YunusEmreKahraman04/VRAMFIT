<p align="center">
  <img src="assets/logo.svg" alt="vramfit logo" width="84" />
</p>

<h1 align="center">vramfit</h1>

<p align="center">
  <strong>Live VRAM, KV-Cache, Context-Length &amp; Throughput Profiler + Obsidian Telemetry Desktop HUD for Local LLMs.</strong>
</p>

Stop relying on static VRAM calculators. `vramfit` measures **real runtime peak VRAM**, **AMD GTT / host RAM spillover**, **Ollama silent CPU layer splits**, **silent context clamping & prompt truncation**, **prefill speed**, and **token generation speed** across context lengths and KV-cache quantizations — with **zero external Python dependencies** (Python 3.10+ stdlib only).

<p align="center">
  <img src="assets/hud.gif" alt="vramfit Obsidian Telemetry HUD live telemetry & VRAM unload on RX 7900 XT" width="340" />
  <br />
  <img src="assets/hud_pill.png" alt="vramfit Micro-Pill collapsed mode" width="240" />
</p>

<p align="center">
  <em>Obsidian Telemetry HUD (expanded &amp; Micro-Pill modes) — designed with Google Stitch (<a href="DESIGN_SYSTEM.md">DESIGN_SYSTEM.md</a>).</em>
</p>

---

## Why vramfit?

Static formulas miss the failure modes that actually break or slow down local LLM setups:
- **Prefill compute-buffer spikes** that OOM even when weights + KV-cache theoretically fit.
- **Silent spillover (`SPILL`)** into host RAM / AMD GTT that drops decode from `60 t/s` to `8 t/s` without crashing.
- **Silent CPU offloading (`CPU_SPLIT`)** where Ollama quietly moves layers off the GPU.
- **Silent context clamping (`CAPPED`) & truncation (`TRUNCATED`)** when a server caps `num_ctx` below what you requested.

---

## Hardware Support Matrix

`vramfit` automatically detects GPUs and selects the **highest-VRAM discrete GPU** (ignoring low-VRAM integrated GPUs unless overridden via `--gpu`).

| Platform / Vendor | VRAM | Spillover (GTT / RAM) | Thermal / Power / Util | Mechanism |
|---|---|---|---|---|
| **Linux · AMD (ROCm / Vulkan)** | Yes | Yes (GTT + RAM) | Yes (`°C`, `W`, `GPU%`) | `/sys/class/drm/card*/device/` + `hwmon` |
| **Linux & Windows · NVIDIA** | Yes | Yes (RAM + Gen cliff) | Yes (`°C`, `W`, `GPU%`) | `nvidia-smi` (`CREATE_NO_WINDOW` on Windows) |
| **macOS · Apple Silicon** | Unified | Unified RAM | — | `sysctl` + `vm_stat` |
| **Windows · AMD** | N/A *(fallback)* | Yes (RAM + Gen cliff) | — | Falls back cleanly to System RAM + Prefill/Gen throughput (no dedicated Windows AMD VRAM API in stdlib) |

*Note: When `--url` points to a non-localhost/remote server, `vramfit` automatically disables local GPU VRAM checks (speed-only mode) so local VRAM is never mixed with remote throughput. Pass `--force-local-gpu` to override.*

---

## Status Codes & Detection Thresholds

Every benchmark step is automatically classified and halts heavier contexts in that KV tier when a hard limit or silent failure is hit:

| Status | Trigger Condition (Default) | Override / Tuning Flag |
|---|---|---|
| `OK` / `OK ★` | Within all limits; `★` marks the Sweet Spot (largest `ctx` retaining `≥ 70%` of peak decode speed) | — |
| `LIMIT` | Peak (or post-load) VRAM `≥ 92%` of total GPU VRAM | `--vram-limit 92` |
| `SPILL` | AMD `GTT Δ ≥ 512 MiB`, **or** System `RAM Δ ≥ 1024 MiB` combined with `≥ 45%` generation drop | `--gtt-spill-mb`, `--ram-spill-mb`, `--gen-drop-pct`, `--no-stop-on-spill` |
| `CPU_SPLIT` | Ollama `/api/ps` reports `< 98%` of model weights in VRAM (`size_vram / size`) | `--no-stop-on-spill` |
| `CAPPED` | Ollama `/api/ps` reports allocated `context_length < requested ctx` | — |
| `TRUNCATED` | Returned `prompt_tokens < 65%` of target prompt length (for targets `≥ 1000` tok) | — |
| `OOM` | Server crash / HTTP error matching CUDA, ROCm, Vulkan, or ggml allocation failure patterns | — |
| `TIMEOUT` | Request or server startup exceeded timeout | `--timeout`, `--startup-timeout` |
| `SKIPPED` | Skipped because a smaller context in the same KV tier hit a limit or error | — |

---

## Real-World Example (RX 7900 XT 20 GB · ROCm · `qwen3:14b`)

```text
GPU: AMD Navi 31 [Radeon RX 7900 XT] (19.98 GB VRAM) | Backend: Ollama native (Flash Attn ON)
```

| Context | KV-Cache | Prompt | Peak VRAM | VRAM % | GTT Δ | Prefill | Gen | Status |
|---:|---|---:|---:|---:|---:|---:|---:|---|
| 4096 | `ollama` | 2792 | 11.02 GB | 55.1% | +0.03 GB | 1572 t/s | 60.9 t/s | `OK` |
| 8192 | `ollama` | 5981 | 11.82 GB | 59.1% | +0.03 GB | 1525 t/s | 57.8 t/s | `OK` |
| 16384 | `ollama` | 11926 | 13.14 GB | 65.7% | +0.06 GB | 1327 t/s | 51.7 t/s | **OK ★** |
| 32768 | `ollama` | 25180 | 15.64 GB | 78.3% | +0.03 GB | 1024 t/s | 42.2 t/s | `OK` |
| 40960 | `ollama` | 30006 | 16.76 GB | 83.8% | +0.00 GB | 938 t/s | 39.7 t/s | `OK` |
| 65536 | `ollama` | 20482 | 16.77 GB | 83.9% | +0.01 GB | 1103 t/s | 45.2 t/s | `TRUNCATED` |

---

## Installation & Quick Start

Zero external dependencies — run straight from a clone, or invoke directly with `uvx` / `pipx`:

```bash
# Option A — Zero-install via uvx (no clone needed)
uvx --from git+https://github.com/YunusEmreKahraman04/VRAMFIT.git vramfit --probe

# Option B — Install globally via pipx (gives `vramfit` and `vramfit-hud`)
pipx install git+https://github.com/YunusEmreKahraman04/VRAMFIT.git

# Option C — Clone & run directly (pure Python 3.10+ stdlib)
git clone https://github.com/YunusEmreKahraman04/VRAMFIT.git
cd VRAMFIT
python3 bench.py --probe
```

### Common Commands

```bash
# 1) Profile Ollama / OpenAI-compatible endpoint (median of 3 runs, unload VRAM when done)
python3 bench.py \
  --url http://127.0.0.1:11434 \
  --model-name qwen3:14b \
  --ctx 4096,8192,16384,32768 \
  --runs 3 --unload-after \
  --json qwen3_14b.json --markdown

# 2) Managed Mode — sweep Context × KV-Cache with llama-server (auto-picks free port)
python3 bench.py \
  --model /path/to/model.gguf \
  --llama-server /path/to/llama-server \
  --ctx 4096,8192,16384,32768 \
  --kv f16,q8_0,q4_0

# 3) Binary search for exact maximum safe context length
python3 bench.py \
  --url http://127.0.0.1:11434 \
  --model-name qwen3:14b \
  --find-max --min-ctx 4096 --max-ctx 65536 --ctx-step 2048

# 4) Compare two JSON reports, summarize a folder, or export Markdown
python3 bench.py --compare examples/qwen3_14b_7900xt.json examples/qwen3_14b_7900xt_highctx.json
python3 bench.py --summary examples/
python3 bench.py --markdown-from examples/qwen3_14b_7900xt.json

# 5) Launch the Desktop Sticky HUD (Linux GTK3 / Windows & macOS Tkinter)
python3 hud.py
python3 hud.py --install-desktop   # Optional: Ubuntu/Linux app menu shortcut
```

---

## Project Layout

```text
vramfit/
├── hardware.py        # AMD sysfs/hwmon, NVIDIA nvidia-smi, Apple Silicon, MemorySampler
├── backends.py        # OpenAI SSE, Ollama native /api/chat + /api/ps, LlamaServerManager
├── runner.py          # ExternalRunner, Managed Mode, --find-max, --runs median aggregation
├── reports.py         # ASCII tables, Markdown export, --compare, --summary
├── cli.py             # CLI entrypoint (vramfit)
├── hud_common.py      # User report dirs, screen clamping, safe stop, PYTHONPATH helpers
├── hud_controller.py  # Shared async telemetry, Ollama /api/ps, and benchmark controller
├── hud_gtk.py         # Thin Linux GTK3 floating sticky HUD view
├── hud_tk.py          # Thin Windows / macOS Tkinter floating sticky HUD view
└── hud.py             # Cross-platform HUD launcher (vramfit-hud)
```

---

## Tests

```bash
python3 -m unittest discover -s tests -v
```

---

## License

MIT — see [LICENSE](LICENSE).
