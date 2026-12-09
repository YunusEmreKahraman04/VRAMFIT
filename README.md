<p align="center">
  <img src="assets/logo.svg" alt="vramfit logo" width="84" />
</p>

<h1 align="center">vramfit</h1>

<p align="center">
  <strong>Ollama silently truncates 65K context to 20K — and AMD GTT spillover silently tanks decode speed by 7×.</strong><br />
  <code>vramfit</code> catches both in real time with a zero-dependency CLI profiler and floating desktop HUD.
</p>

Stop trusting static VRAM calculators. `vramfit` measures **real runtime peak VRAM**, **AMD GTT / host RAM spillover**, **Ollama silent CPU layer splits**, **silent context clamping & prompt truncation**, **top VRAM-hogging processes**, **prefill speed**, and **token generation speed** across context lengths and KV-cache quantizations — using **Python 3.10+ stdlib only** (`0` external Python dependencies).

<p align="center">
  <img src="assets/hud.gif" alt="vramfit Desktop HUD — live sparkline, Top VRAM Processes & VRAM unload on RX 7900 XT" width="350" />
  &nbsp;&nbsp;
  <img src="assets/hud_light.png" alt="vramfit Desktop HUD — Light Theme" width="350" />
  <br /><br />
  <img src="assets/hud_pill.png" alt="vramfit Compact Pill mode with inline VRAM unload" width="330" />
</p>

<p align="center">
  <em>Dark &amp; Light themes (<code>◐</code> toggle) + Compact Pill mode — native Linux GTK3 &amp; Windows/macOS Tkinter.</em>
</p>

---

## Desktop HUD Highlights (`v1.0.2`)

- **Stacked VRAM Bar (Ollama vs Other Apps):** Physical GPU VRAM bar splits live occupancy into **Light Blue** (Ollama / LLM weights + KV-cache) and **Red** (all other desktop/background apps) with an inline `Ollama · Other · Free` breakdown.
- **Minimalist Pro GUI (Dark & Light Themes):** 1-click **`◐`** theme toggle (`--theme dark|light`) with crisp `1px` borders, live sparkline, and zero outer shadow halo.

- **Who Is Eating My VRAM? (Top VRAM Processes):** Zero-dependency GPU process monitor inside the drawer and `--probe` — reads Linux AMD `/proc/<pid>/fdinfo` (`drm-memory-vram`, deduplicated by `drm-client-id`), NVIDIA `nvidia-smi --query-compute-apps`, and merges Dockerized Ollama `/api/ps` VRAM so hidden browser/Electron/container hogs show up instantly.
- **1-Click Compact Pill (`▬` / `⤢`):** Shrinks the HUD into a sleek single-row corner capsule (`13.1/20.0 GB · 62°C · 142W · qwen3:14b [⏏]`) so you can keep it open all day while coding or gaming.
- **Live Spillover & Thermal Pulse Alerts:** Frame smoothly pulses amber/crimson when VRAM exceeds `90%`/`92%`, AMD GTT spikes `+512 MiB`, or GPU thermals overheat — with optional one-shot Linux `notify-send` desktop alerts.
- **2-Click `⚡ Max Ctx` + Ready-to-Paste Command:** Pick any Ollama model or local `.gguf` file, run binary search live on the oscilloscope sparkline, and copy the optimal `OLLAMA_CONTEXT_LENGTH=... ollama run ...` or `llama-server ...` command with one click (`⧉ Copy`).
- **Idle Auto-Unload Guardian (`⏱ Auto-Unload`):** Automatically frees VRAM (`keep_alive=0`) when GPU utilization stays `< 5%` for `1m / 2m / 5m` — ideal for 6–8 GB laptops or switching straight from local LLMs to gaming.

---

## Why Static VRAM Calculators Lie

Formulas miss the runtime failures that actually break or crawl local LLM setups:
- **Prefill compute-buffer spikes** that OOM even when model weights + KV-cache theoretically fit.
- **Silent spillover (`SPILL`)** into host RAM / AMD GTT that drops generation from `60 t/s` to `8 t/s` without crashing.
- **Silent CPU offloading (`CPU_SPLIT`)** where Ollama quietly pushes layers off the GPU.
- **Silent context clamping (`CAPPED`) & truncation (`TRUNCATED`)** where Ollama silently caps `num_ctx` below what you requested (e.g. requesting `65536` on `qwen3:14b` and silently getting `20K–40K`).

---

## Hardware Support Matrix

`vramfit` automatically detects GPUs and selects the **highest-VRAM discrete GPU** (ignoring low-VRAM integrated GPUs unless overridden via `--gpu`).

| Platform / Vendor | VRAM & Top Procs | Spillover (GTT / RAM) | Thermal / Power / Util | Mechanism |
|---|---|---|---|---|
| **Linux · AMD (ROCm / Vulkan)** | Yes (`/proc/*/fdinfo`) | Yes (GTT + RAM) | Yes (`°C`, `W`, `GPU%`) | `/sys/class/drm/card*/device/` + `hwmon` + DRM `fdinfo` |
| **Linux & Windows · NVIDIA** | Yes (`nvidia-smi` + PDH fallback) | Yes (RAM + Shared + Gen cliff) | Yes (`°C`, `W`, `GPU%`) | `nvidia-smi` (PATH / NVSMI / DriverStore) + DXGI/PDH fallback |
| **Windows · AMD / Intel** | Yes (DXGI + PDH `GPU Process Memory`) | Yes (Shared GPU Mem + RAM) | `GPU%` | Native Win32 `dxgi.dll` + `pdh.dll` (`PdhAddEnglishCounterW`, zero deps) |
| **macOS · Apple Silicon** | Unified | Unified RAM | — | `sysctl` + `vm_stat` |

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

## Try It in 5 Seconds

Download ready-to-run installers from **[GitHub Releases (`v1.0.2`)](https://github.com/YunusEmreKahraman04/VRAMFIT/releases/latest)** — or run directly via `uvx` / `pipx` / Python:

- **Windows (Recommended — Zero SmartScreen Warning, Auto-Installs Missing Python/Tkinter):** Download [`install_windows.ps1`](https://github.com/YunusEmreKahraman04/VRAMFIT/releases/latest/download/install_windows.ps1) and run:
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\install_windows.ps1
  ```
  *Verifies SHA-256 against `SHA256SUMS.txt`, auto-installs official signed Python 3.12 via `winget` if missing, optionally offers official `Ollama.Ollama`, and creates a Start Menu shortcut running signed `pythonw.exe` (uninstall anytime with `-Uninstall`).*
- **Windows (Portable EXE ZIP):** Download `vramfit-1.0.2-windows-x64.zip` → unzip & double-click **`vramfit-hud.exe`** (no Python required; unsigned build — click *More info → Run anyway* if SmartScreen prompts).
- **Linux (Ubuntu / Debian):** Download `vramfit_1.0.2_all.deb` → `sudo apt install ./vramfit_1.0.2_all.deb` (adds `vramfit`, `vramfit-hud` & app menu icon).
- **Linux (Arch / Fedora / Any):** Download `vramfit-1.0.2-linux-x64.tar.gz` → extract & run `./install.sh --install-deps`.
- **macOS (Apple Silicon):** Download `vramfit-1.0.2-macos-arm64.zip` → drag **`vramfit HUD.app`** to Applications.

Zero external Python dependencies — or invoke directly from CLI:

```bash
# Option A — Zero-install via uvx (instant probe + top VRAM processes)
uvx --from git+https://github.com/YunusEmreKahraman04/VRAMFIT.git vramfit --probe

# Option B — Install globally via pipx (provides `vramfit` and `vramfit-hud`)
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
python3 hud.py --pill              # Start collapsed in Compact Pill mode
python3 hud.py --install-desktop   # Optional: Ubuntu/Linux app menu shortcut
```

---

## Project Layout

```text
vramfit/
├── hardware.py        # AMD sysfs/hwmon/DRM fdinfo, NVIDIA nvidia-smi, Apple Silicon, Top VRAM Procs
├── backends.py        # OpenAI SSE, Ollama native /api/chat + /api/ps, LlamaServerManager
├── runner.py          # ExternalRunner, Managed Mode, --find-max, --runs median aggregation
├── reports.py         # ASCII tables, Markdown export, --compare, --summary
├── cli.py             # CLI entrypoint (vramfit)
├── hud_graphics.py    # Zero-dependency pure-Python RGBA VRAM gauge (92% tick) & oscilloscope renderer
├── hud_common.py      # Alerts, Idle Auto-Unload, optimal launch command builder, report/config helpers
├── hud_controller.py  # Shared async telemetry, Ollama /api/ps, Top Processes, & benchmark controller
├── hud_gtk.py         # Linux GTK3 floating desktop HUD view (Dark & Light)
├── hud_tk.py          # Windows / macOS Tkinter floating desktop HUD view (Dark & Light)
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
