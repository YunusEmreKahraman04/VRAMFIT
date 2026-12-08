# vramfit Design System — Minimalist Pro GUI (Dark & Light)

> Designed with Google Stitch MCP (`projects/2425683143854883776` · screens `4ddf0c01ece143638cd4dea04a6e0610` Dark & `86cb4e4a8bcc4725a5e9266db8bf9d2f` Light) and implemented 1:1 in native GTK3 (`hud_gtk.py` + `hud_graphics.py`) and Tkinter (`hud_tk.py`).

## Aesthetic Direction
**Precision Minimalist Utility (Linear / GitHub Pro × Hardware Telemetry)**
- **100% opaque, zero outer halo** — crisp `1px` border (`8px` radius card, `999px` Compact Pill) with zero translucent margin or muddy drop-shadow ring.
- **Restrained single-tone precision palette** with live **Dark / Light theme toggle (`◐`)** — slate-blue (`#58A6FF`) in Dark and cobalt (`#2563EB`) in Light for the VRAM bar, live sparkline, and active accents, reserving amber and crimson strictly for warnings, spillover, and the 92% safety limit tick.
- Monospace `tabular-nums` on every live numeric readout so updates never jitter.

## Color Tokens (Dark & Light)

| Token | Dark (`--theme dark`) | Light (`--theme light`) | Usage |
|---|---|---|---|
| `bg.panel` | `#14171C` | `#FFFFFF` | Main opaque HUD panel & Compact Pill |
| `bg.canvas` | `#0E1014` | `#F8FAFC` | Recessed drawer & sparkline strip |
| `bg.control` | `#1B1F26` | `#F1F5F9` | Sweet Spot pill, secondary controls, gauge track |
| `bg.input` | `#14161A` | `#FFFFFF` | Endpoint input, dropdowns, Top VRAM Processes well |
| `border.hairline` | `rgba(255, 255, 255, 0.08)` | `#E2E8F0` | Section dividers & 3-column metric hairlines |
| `text.primary` | `#F3F4F6` | `#0F172A` | Hero VRAM figure, metrics, model names |
| `text.secondary` | `#8B949E` | `#475569` | Sensors (`°C · W · %`), units, labels |
| `text.muted` | `#6E7681` | `#64748B` | Ghost header icons, section micro-titles |
| `accent.blue` | `#58A6FF` | `#2563EB` | Precision VRAM bar, live sparkline, active pin, Sweet Spot `GEN` |
| `cta.primary` | `#F3F4F6` (fg `#0E1014`) | `#0F172A` (fg `#FFFFFF`) | High-contrast monochrome `▶ Run` button |
| `semantic.ok` | `#3FB950` | `#16A34A` | Live status dot, `100% GPU`, `OK` / `OK ★` |
| `semantic.warn` | `#D29922` | `#D97706` | `WARN`, `SPILL`, `CAPPED`, `TRUNCATED`, warning pulse |
| `semantic.danger` | `#F85149` | `#DC2626` | 92% safety tick mark, `LIMIT` / `OOM`, critical pulse |

## Zero-Dependency Native Graphics (`vramfit/hud_graphics.py`)
- **2-Segment Stacked VRAM Bar:** Pure-Python RGBA renderer showing physical GPU VRAM occupancy with **Light Blue (`#58A6FF` / `#38BDF8`)** for Ollama / LLM weights + KV-cache and **Red (`#F85149` / `#EF4444`)** for all other desktop/background applications inside the same bar.
- **Live Sparkline Strip:** Smooth antialiased `#58A6FF` / `#2563EB` polyline with subtle `16%` vertical gradient fill and crisp live tip dot (shifts to amber/crimson during alerts).
