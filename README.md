# vramfit

**Live VRAM, KV-Cache, Context-Length & Throughput Profiler + Desktop Sticky HUD for Local LLMs.**

Stop relying on static VRAM calculators. `vramfit` measures **real runtime peak VRAM**, **AMD GTT / system RAM spillover**, **Ollama silent CPU layer splits**, **silent prompt truncation**, **prefill (`prompt eval`) speed**, and **token generation speed** across context lengths and KV-cache quantizations — with **zero external Python dependencies** (Python 3 stdlib only).

---

## Why vramfit?

Static formulas miss the things that actually break or slow down local LLM setups:
- **Prefill compute-buffer spikes** that trigger OOM even when model + KV-cache theoretically fit.
- **Silent spillover (`SPILL`)** into host RAM / AMD GTT that drops generation from `60 t/s` to `8 t/s` without crashing.
- **Silent CPU offloading (`CPU_SPLIT`)** where Ollama quietly moves layers off the GPU.
- **Silent context truncation (`TRUNCATED`)** when a server caps prompts below your requested context window.

---

## Features

- **Zero-dependency CLI (`bench.py`):** Runs on Python 3.10+ stdlib only — no `pip install` or `venv` needed.
- **Two Profiling Modes:**
  - **Managed Mode (`--model model.gguf`):** Automatically spawns `llama-server` for each `(KV-Cache × Context)` pair (`f16`, `q8_0`, `q4_0`), polls `/health`, measures base + peak VRAM during inference, and outputs the ready-to-copy `llama-server` command for your Sweet Spot.
  - **External Endpoint Mode (`--url http://127.0.0.1:11434`):** Connects to Ollama (auto-detects native `/api/chat` and sets real `options.num_ctx`), `llama-server`, LM Studio, or vLLM.
- **Multi-Vendor Hardware Telemetry:**
  - **Linux AMD:** `/sys/class/drm/card*/device/` (`VRAM`, `GTT`, `gpu_busy_percent`, `hwmon` temp °C & PPT watts) with automatic discrete GPU selection (ignores low-VRAM iGPUs).
  - **NVIDIA (Linux & Windows):** `nvidia-smi` (`VRAM`, utilization %, temp °C, power draw W).
  - **macOS Apple Silicon:** Unified Memory telemetry via `sysctl` / `vm_stat`.
- **Community-Friendly Tools:**
  - `--find-max`: Binary search to find the exact maximum safe context length for your GPU.
  - `--compare a.json b.json`: Side-by-side diff of two runs (`f16` vs `q8_0`, or GPU A vs GPU B).
  - `--markdown` / `--markdown-from`: Generates ready-to-paste Reddit / GitHub benchmark tables.
  - `--summary`: Scans a folder of JSON reports into a single hardware-model cheat sheet.
- **Desktop Sticky HUD (`hud.py`):**
  - Lightweight, draggable, translucent dark-glass GTK3 floating widget for Linux desktops (with double-layer contrast contour for bright/white backgrounds).
  - Live VRAM bar + sparkline, GTT/RAM, live `°C · W · GPU%`, Ollama loaded model + GPU% split + one-click **`⏏` Unload VRAM**, **`📋 MD`** clipboard export, position persistence, and `--install-desktop` app launcher.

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

*`vramfit` automatically caught Ollama silently truncating prompts above `qwen3:14b`'s 40K ceiling at `65536`.*

---

## Quick Start

### 1. Probe Your Hardware
```bash
python3 bench.py --probe
```

### 2. Profile an Ollama / OpenAI-Compatible Server
```bash
python3 bench.py \
  --url http://127.0.0.1:11434 \
  --model-name qwen3:14b \
  --ctx 4096,8192,16384,32768 \
  --json qwen3_14b.json \
  --markdown
```

### 3. Profile a GGUF Model Across Context × KV-Cache (`llama-server` Managed Mode)
```bash
python3 bench.py \
  --model /path/to/model.gguf \
  --llama-server /path/to/llama-server \
  --ctx 4096,8192,16384,32768 \
  --kv f16,q8_0,q4_0 \
  --json results.json
```

### 4. Find Exact Max Context (Binary Search)
```bash
python3 bench.py \
  --url http://127.0.0.1:11434 \
  --model-name qwen3:14b \
  --find-max --min-ctx 4096 --max-ctx 65536 --ctx-step 2048
```

### 5. Compare Two Reports & Summarize
```bash
python3 bench.py --compare examples/qwen3_14b_7900xt.json examples/qwen3_14b_7900xt_highctx.json
python3 bench.py --summary examples/
python3 bench.py --markdown-from examples/qwen3_14b_7900xt.json
```

### 6. Launch the Desktop Sticky HUD (Linux GTK3)
```bash
python3 hud.py
# Optional: add to Ubuntu / Linux application menu
python3 hud.py --install-desktop
```

---

## Roadmap

- [ ] Windows / macOS `tkinter` fallback for `hud.py` (for field laptops like RTX 3060 Mobile on Windows)
- [ ] Concurrency sweep (`--concurrency 2,4`) for multi-slot VRAM & aggregate throughput profiling
- [ ] `ubatch` / `batch` sweep in Managed Mode for prefill optimization
- [ ] `pyproject.toml` packaging (`uvx` / `pipx` one-liner)

---

## License

MIT — see [LICENSE](LICENSE).
