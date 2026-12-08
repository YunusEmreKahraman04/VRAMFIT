# vramfit Design System — Obsidian Telemetry

> Generated with Google Stitch MCP (`projects/2425683143854883776` · design system `assets/f9aba33c98d3409b9533f3baef372645`) and adapted for native GTK3 (`hud_gtk.py`) and Tkinter (`hud_tk.py`) floating desktop widgets.

## Aesthetic Direction
**Tactile Hardware Telemetry (Teenage Engineering × GPU Oscilloscope)**
- Deep translucent obsidian glass floating cleanly above both bright white documents and dark terminals via a **double-layer contrast contour**.
- Zero heavy card chrome or cluttered button borders — visual structure comes from `1px` hairlines (`rgba(255, 255, 255, 0.07)`), subtle surface recesses (`#05080f`), and disciplined negative space.
- Monospace `tabular-nums` on every live numeric readout so updates never jitter.

## Color Tokens

| Token | Value | Usage |
|---|---|---|
| `surface.obsidian` | `rgba(9, 13, 22, 0.86)` (`#090d16`) | Main floating HUD & Micro-Pill body |
| `surface.obsidian.light` | `rgba(9, 13, 22, 0.72)` | Light-glass opacity mode (`◐`) |
| `surface.obsidian.solid` | `rgba(9, 13, 22, 0.96)` | High-contrast solid mode (`◐`) |
| `surface.well` | `#05080f` (`rgba(5, 8, 15, 0.88)`) | Recessed inputs, dropdowns, sparkline well, results table |
| `surface.hover` | `#111827` | Subtle hover highlight on ghost icons & rows |
| `border.outer` | `rgba(0, 0, 0, 0.92)` | Outer dark contrast contour (legible on pure white) |
| `border.hairline` | `rgba(255, 255, 255, 0.08)` | Inner glass rim & `1px` section dividers |
| `text.primary` | `#f8fafc` | Hero VRAM figure, primary metrics, headings |
| `text.secondary` | `#cbd5e1` | Hardware labels, loaded model name, table data |
| `text.muted` | `#64748b` | Units (`GB`, `t/s`), field captions, inactive icons |
| `accent.cyan` | `#00e5ff` | Primary CTA (`▶ Run`), live GEN speed, sparkline, active pin, focus rings |
| `semantic.emerald` | `#10b981` | Live pulse dot, healthy VRAM bar, `100% GPU`, `OK` status |
| `semantic.gold` | `#fbbf24` | Sweet Spot line (`★`) and `OK ★` badge |
| `semantic.amber` | `#f59e0b` | Elevated VRAM (`75–89%`), `SPILL` / `CPU_SPLIT` / `CAPPED` / `TRUNCATED`, `⏏` hover |
| `semantic.crimson` | `#ef4444` | Critical VRAM (`≥ 90%`), `LIMIT` / `OOM` / `ERROR`, stop action |

## Typography
- **UI Labels & Headers:** `Inter` / `Ubuntu` / `Cantarell` — tracked uppercase micro-headers (`10px`, `letter-spacing: 0.08em`, weight `600`).
- **Telemetry & Tables:** `JetBrains Mono` / `Ubuntu Mono` / `DejaVu Sans Mono` — `tabular-nums`, right-aligned numeric columns.
  - Hero VRAM used: `16px` bold `#ffffff` paired with `11.5px` `#64748b` total.
  - Primary stat strip (`PREFILL`, `GEN`, `PEAK`): `13px` bold with muted inline units.
  - Results table: `10.5px` monospace with semantic color highlights.

## Layout & Modes
1. **Micro-Pill (Collapsed):** Single-line obsidian capsule (`border-radius: 999px`) showing `● 11.4/20G · 36°C · 51.7 t/s` + expand (`⤢`) icon.
2. **Compact Telemetry HUD (~330px wide):**
   - Frameless ghost header (`● VRAMFIT` + subtle borderless micro-icons)
   - Hardware + thermal/power telemetry row
   - Hero VRAM readout + gradient gauge bar + recessed sparkline well + GTT/RAM split line
   - Hairline-separated Ollama loaded model strip + inline `⏏` unload button
   - 3-column hairline-divided telemetry strip (`PREFILL | GEN | PEAK`) + gold `★ Sweet Spot` line
3. **Expanded Benchmark Drawer:**
   - Recessed `#05080f` Endpoint URL input (`#00e5ff` focus & selection, overriding OS orange focus)
   - Optional multi-GPU selector, Model & Context Preset dropdowns
   - Electric cyan `#00e5ff` primary `▶ Run` button + report selector + ghost `MD` copy button
   - Color-coded monospace results table (`OK` emerald, `OK ★` gold, warnings amber, errors crimson)
