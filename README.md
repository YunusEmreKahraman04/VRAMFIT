# vramfit

**Live VRAM, KV-Cache, Context-Length & Throughput Profiler + Desktop Sticky HUD for Local LLMs.**

Stop relying on static VRAM calculators. `vramfit` measures **real runtime peak VRAM**, **AMD GTT / host RAM spillover**, **Ollama silent CPU layer splits**, **silent context clamping & prompt truncation**, **prefill speed**, and **token generation speed** across context lengths and KV-cache quantizations — with **zero external Python dependencies** (Python 3.10+ stdlib only).

<p align="center">
  <img src="assets/hud.png" alt="vramfit Desktop Sticky HUD on RX 7900 XT" width="360" />
</p>

---

## Why vramfit?

Static formulas miss the failure modes that actually break or slow down local LLM setups:
- **Prefill compute-buffer spikes** that OOM even when weights + KV-cache theoretically fit.
- **Silent spillover (`SPILL`)** into host RAM / AMD GTT that drops decode from `60 t/s` to `8 t/s` without crashing.
- **Silent CPU offloading (`CPU_SPLIT`)** where Ollama quietly moves layers off the GPU.
- **Silent context clamping (`CAPPED`) & truncation (`TRUNCATED`)** when a server caps `num_ctx` below what you requested.

---

## Features

- **Zero External Dependencies:** Pure Python 3.10+ stdlib. Run directly via `python3 bench.py` or install cleanly with `pip install -e .` (`vramfit` & `vramfit-hud`).
- **Automatic Hardware Detection (Discrete GPU First):**
  - **Linux AMD:** `/sys/class/drm/card*/device/` (`VRAM`, `GTT`, `gpu_busy_percent`, `hwmon` temp °C & PPT watts) — automatically picks the highest-VRAM discrete GPU and ignores low-VRAM iGPUs.
  - **NVIDIA (Linux & Windows):** `nvidia-smi` (`VRAM`, utilization %, temp °C, power draw W).
  - **macOS Apple Silicon:** Unified Memory telemetry via `sysctl` / `vm_stat`.
- **Two Profiling Modes:**
  - **Managed Mode (`--model model.gguf`):** Automatically spawns `llama-server` per `(KV-Cache × Context)` pair (`f16`, `q8_0`, `q4_0`), polls `/health`, captures base & peak VRAM, isolates failures per KV tier, and outputs the copy-pasteable `llama-server` command for your Sweet Spot.
  - **External Endpoint Mode (`--url http://127.0.0.1:11434`):** Connects to Ollama (auto-detects native `/api/chat` + real `options.num_ctx` + `/api/ps`), `llama-server`, LM Studio, or vLLM.
- **Built for Sharing & Automation:**
  - `--find-max`: Stateful binary search to pinpoint the exact maximum safe context length.
  - `--compare a.json b.json`: Side-by-side diff (`f16` vs `q8_0`, or GPU A vs GPU B).
  - `--markdown` / `--markdown-from`: Ready-to-paste Reddit / GitHub benchmark tables.
  - `--summary`: Consolidated hardware-model cheat sheet across all JSON reports in a folder.
  - `--jsonl-events`: Machine-readable JSONL event stream on stdout.
- **Cross-Platform Desktop Sticky HUD (`hud.py` / `vramfit-hud`):**
  - **Linux:** Frameless translucent dark-glass **GTK3** sticky widget with double-layer contrast contour (legible over white & dark windows), live VRAM bar + sparkline, `°C · W · %`, Ollama loaded model + one-click **`⏏` Unload VRAM**, **`📋 MD`** clipboard copy, opacity toggle (`◐`), corner snap (`◧`/`◨`), position persistence, and `--install-desktop`.
  - **Windows & macOS:** Automatic **Tkinter** sticky-note HUD fallback with matching controls (`--backend auto|gtk|tk`).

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

## Quick Start

Run directly without installing anything, or install as CLI commands (`pip install -e .`):

```bash
# 1) Probe detected GPU, VRAM/GTT, sensors, and recommended contexts
python3 bench.py --probe

# 2) Profile an Ollama or OpenAI-compatible server
python3 bench.py \
  --url http://127.0.0.1:11434 \
  --model-name qwen3:14b \
  --ctx 4096,8192,16384,32768 \
  --json qwen3_14b.json \
  --markdown

# 3) Profile a GGUF model across Context × KV-Cache (llama-server Managed Mode)
python3 bench.py \
  --model /path/to/model.gguf \
  --llama-server /path/to/llama-server \
  --ctx 4096,8192,16384,32768 \
  --kv f16,q8_0,q4_0

# 4) Find exact max safe context via binary search
python3 bench.py \
  --url http://127.0.0.1:11434 \
  --model-name qwen3:14b \
  --find-max --min-ctx 4096 --max-ctx 65536 --ctx-step 2048

# 5) Compare reports, summarize, or export Markdown
python3 bench.py --compare examples/qwen3_14b_7900xt.json examples/qwen3_14b_7900xt_highctx.json
python3 bench.py --summary examples/
python3 bench.py --markdown-from examples/qwen3_14b_7900xt.json

# 6) Launch the Desktop Sticky HUD (auto-selects GTK3 on Linux, Tkinter on Windows/macOS)
python3 hud.py
python3 hud.py --install-desktop   # Optional: Ubuntu/Linux app menu entry
```

---

## Project Layout

```text
vramfit/
├── hardware.py    # AMD sysfs/hwmon, NVIDIA nvidia-smi, Apple Silicon, MemorySampler
├── backends.py    # OpenAI SSE, Ollama native /api/chat + /api/ps, LlamaServerManager
├── runner.py      # ExternalRunner, Managed Mode, --find-max, safety/anomaly detection
├── reports.py     # ASCII tables, Markdown export, --compare, --summary
├── cli.py         # CLI entrypoint (vramfit)
├── hud_common.py  # Shared HUD config, report discovery & mini table helpers
├── hud_gtk.py     # Linux GTK3 floating sticky HUD
├── hud_tk.py      # Windows / macOS Tkinter floating sticky HUD
└── hud.py         # Cross-platform HUD launcher (vramfit-hud)
```

---

## Tests

```bash
python3 -m unittest discover -s tests -v
```

---

## Roadmap

- [ ] Real multi-GPU community table: RX 7900 XT (20 GB) vs RTX 3060 Mobile (6 GB)
- [ ] Concurrency sweep (`--concurrency 2,4`) for multi-slot VRAM & aggregate throughput profiling
- [ ] `ubatch` / `batch` sweep in Managed Mode for prefill tuning
- [ ] Managed Mode (GGUF) launcher inside the Desktop HUD drawer

---

## License

MIT — see [LICENSE](LICENSE).
