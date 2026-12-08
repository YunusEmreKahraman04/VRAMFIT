# vramfit Design System — Obsidian Telemetry (1:1 Opaque Stitch Spec)

> Generated with Google Stitch MCP (`projects/2425683143854883776` · design system `assets/f9aba33c98d3409b9533f3baef372645`) and implemented 1:1 in native GTK3 (`hud_gtk.py` + `hud_graphics.py`) and Tkinter (`hud_tk.py`).

## Aesthetic Direction
**Opaque Tactile Hardware Telemetry (Obsidian Instrument × GPU Oscilloscope)**
- **100% opaque obsidian body (`#090d16`)** with a crisp `1px` outer contour (`#020409`) and `1px` inner hairline (`rgba(255, 255, 255, 0.10)`) — zero muddy wallpaper bleed-through, razor-sharp over both pure white documents and dark terminals.
- Structure comes from subtle surface tier shifts (`#090d16` card → `#0d1320` active Ollama strip → `#060910` drawer → `#05080f` recessed wells) and `1px` horizontal/vertical hairlines.
- Monospace `tabular-nums` on every live numeric readout so updates never jitter.

## Color Tokens

| Token | Value | Usage |
|---|---|---|
| `surface.obsidian` | `#090d16` | Main opaque HUD card & Compact Pill body |
| `surface.ollama` | `#0d1320` | Active Ollama model status band |
| `surface.drawer` | `#060910` | Recessed expandable benchmark & diagnostics drawer |
| `surface.well` | `#05080f` | Inputs, dropdowns, oscilloscope sparkline well, Top VRAM Processes well |
| `border.outer` | `#020409` | Outer crisp contrast contour |
| `border.hairline` | `rgba(255, 255, 255, 0.08)` | Section & 3-column metric dividers |
| `text.primary` | `#f8fafc` | Hero VRAM readout, primary metrics, active model name |
| `text.secondary` | `#cbd5e1` | Hardware labels, table rows, input values |
| `text.muted` | `#64748b` | Units (`GB`, `t/s`), micro-headers, idle icons |
| `accent.cyan` | `#00e5ff` / `#22d3ee` | Primary `▶ Run` CTA, live `GEN` speed, oscilloscope trace, sensor readout, focus rings |
| `semantic.emerald` | `#10b981` / `#34d399` | Live pulse dot, healthy VRAM %, `100% GPU`, `OK` status |
| `semantic.gold` | `#fbbf24` / `#fcd34d` | `★ Sweet Spot` row and `OK ★` highlight |
| `semantic.amber` | `#f59e0b` | Warning border pulse (`VRAM ≥ 90%`, `TEMP ≥ 83°C`), `SPILL` / `CPU_SPLIT` / `CAPPED` / `TRUNCATED` |
| `semantic.crimson` | `#ef4444` / `#fb7185` | Critical border pulse (`SPILLOVER`, `VRAM ≥ 92%`, `TEMP ≥ 90°C`), 92% safety limit tick mark |

## Zero-Dependency Native Graphics (`vramfit/hud_graphics.py`)
- **VRAM Gradient Gauge Bar:** Pure-Python RGBA renderer drawing the Stitch emerald → mint → amber → crimson bar with an overhanging `#fb7185` vertical **92% safety limit tick mark**.
- **Live Oscilloscope Sparkline:** Smooth antialiased `#22d3ee` polyline with vertical `#00e5ff` translucent gradient fill and a glowing right-edge live dot (automatically shifts to amber/crimson during alerts).

## Layout & Modes
1. **Compact Pill (`▬` / `⤢`):** Single-row opaque capsule (`border-radius: 999px`) showing `● 13.1/20.0 GB · 62°C · 142W · qwen3:14b` + inline `[⏏]` Unload + `[⤢]` Expand.
2. **Obsidian Telemetry Card (`330px` wide):**
   - Ghost header (`● VRAMFIT` + dynamic alert chip when warning/critical + frameless micro-icons)
   - Hardware + cyan thermal/power/util strip
   - Hero VRAM readout + 1:1 gradient bar w/ 92% tick + oscilloscope sparkline + split `GTT · RAM` line
   - Active Ollama model strip (`● model · 100% GPU · VRAM`) + idle countdown badge + `⏏` unload button
   - 3-column hairline-divided telemetry strip (`PREFILL | GEN | PEAK`) + gold `★ Sweet Spot` row
3. **Recessed Drawer (`#060910`):**
   - Endpoint URL + refresh, multi-GPU selector, Model + local `GGUF` picker + Preset dropdown
   - `▶ Run` + 1-click **`⚡ Max Ctx`** binary search + Report selector + `MD` copy
   - **Optimal Launch Command** copy bar (`OLLAMA_CONTEXT_LENGTH=... ollama run ...` or `llama-server ...` + `⧉ Copy`)
   - Color-coded monospace results table
   - **Top VRAM Processes** panel (Linux AMD `/proc/<pid>/fdinfo` DRM + NVIDIA `nvidia-smi` + Docker Ollama merge)
   - **Guardrails Footer:** `⏱ Auto-Unload (Off / 1m / 2m / 5m)` + `🔔 Spill Alerts (On / Off)`
