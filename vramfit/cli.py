"""Command-line interface for vramfit."""

from __future__ import annotations

import argparse
import json
import logging
import platform
import shlex
import sys
import time
from dataclasses import asdict
from pathlib import Path

from . import (
    DEFAULT_CONTEXTS,
    DEFAULT_ENDPOINT,
    DEFAULT_FILL_RATIO,
    DEFAULT_FLASH_ATTN,
    DEFAULT_GEN_DROP_PCT,
    DEFAULT_GPU_LAYERS,
    DEFAULT_GTT_SPILL_MB,
    DEFAULT_KV_CACHE_TYPES,
    DEFAULT_LLAMA_SERVER_BIN,
    DEFAULT_MANAGED_PORT,
    DEFAULT_MAX_TOKENS,
    DEFAULT_RAM_SPILL_MB,
    DEFAULT_SAMPLE_INTERVAL_SEC,
    DEFAULT_STARTUP_TIMEOUT_SEC,
    DEFAULT_TIMEOUT_SEC,
    DEFAULT_VRAM_LIMIT_PCT,
    GIB,
    __version__,
    configure_stdio_utf8,
)
from .backends import detect_endpoint_model_name, is_local_url
from .hardware import (
    GpuDevice,
    RamSnapshot,
    auto_contexts_for_gpu,
    discover_gpus,
    list_vram_processes,
    read_ram_snapshot,
    select_gpu,
)
from .reports import (
    fmt_gb,
    fmt_tps,
    format_markdown_report,
    parse_kv_spec,
    pick_recommendations,
    print_table,
    run_compare_reports,
    run_summary_reports,
)
from .runner import emit_event, log_msg, run_external_mode, run_find_max_external, run_managed_mode


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="vramfit",
        description="Live VRAM, KV-cache, context-length, and throughput profiler for local LLMs.",
    )
    mode = p.add_mutually_exclusive_group()
    mode.add_argument(
        "--model",
        type=str,
        default=None,
        help="Managed Mode: path to GGUF model (auto-launches llama-server per KV-Cache x Context).",
    )
    mode.add_argument(
        "--url",
        type=str,
        default=None,
        help=f"External Mode: OpenAI-compatible or Ollama server URL (e.g. {DEFAULT_ENDPOINT}).",
    )
    p.add_argument("--probe", action="store_true", help="Print detected GPU, VRAM/GTT, sensors, and RAM then exit.")
    p.add_argument("--ctx", type=str, default=None, help="Comma-separated context sizes (default: auto by GPU VRAM).")
    p.add_argument(
        "--kv",
        type=str,
        default=",".join(DEFAULT_KV_CACHE_TYPES),
        help="KV-cache types for Managed Mode (e.g. f16,q8_0,q4_0 or q8_0/q4_0).",
    )
    p.add_argument("--kv-label", type=str, default="server", help="KV-cache label shown in External Mode.")
    p.add_argument(
        "--flash-attn",
        type=str,
        default=DEFAULT_FLASH_ATTN,
        choices=["on", "off", "auto", "none"],
        help=f"Flash Attention setting for llama-server (default: {DEFAULT_FLASH_ATTN}).",
    )
    p.add_argument("--gpu-layers", type=int, default=DEFAULT_GPU_LAYERS, help=f"-ngl value (default: {DEFAULT_GPU_LAYERS}).")
    p.add_argument("--llama-server", type=str, default=DEFAULT_LLAMA_SERVER_BIN, help="Path to llama-server binary.")
    p.add_argument("--port", type=int, default=DEFAULT_MANAGED_PORT, help=f"Port for Managed Mode (default: {DEFAULT_MANAGED_PORT}).")
    p.add_argument("--extra-args", type=str, default="", help="Extra flags passed to llama-server.")
    p.add_argument("--model-name", type=str, default=None, help="Model name for External Mode (auto-detected if omitted).")
    p.add_argument(
        "--backend",
        type=str,
        default="auto",
        choices=["auto", "openai", "ollama"],
        help="External endpoint protocol (auto detects Ollama via /api/version).",
    )
    p.add_argument("--api-key", type=str, default=None, help="Optional Bearer API key.")
    p.add_argument("--fill-ratio", type=float, default=DEFAULT_FILL_RATIO, help=f"Target context fill ratio (default: {DEFAULT_FILL_RATIO}).")
    p.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS, help=f"Output tokens per step (default: {DEFAULT_MAX_TOKENS}).")
    p.add_argument("--vram-limit", type=float, default=DEFAULT_VRAM_LIMIT_PCT, help=f"VRAM safety threshold %% (default: {DEFAULT_VRAM_LIMIT_PCT}).")
    p.add_argument("--gtt-spill-mb", type=float, default=DEFAULT_GTT_SPILL_MB, help=f"AMD GTT spillover threshold MiB (default: {DEFAULT_GTT_SPILL_MB}).")
    p.add_argument("--ram-spill-mb", type=float, default=DEFAULT_RAM_SPILL_MB, help=f"System RAM spill threshold MiB (default: {DEFAULT_RAM_SPILL_MB}).")
    p.add_argument("--gen-drop-pct", type=float, default=DEFAULT_GEN_DROP_PCT, help=f"Generation cliff %% threshold (default: {DEFAULT_GEN_DROP_PCT}).")
    p.add_argument("--no-stop-on-spill", action="store_true", help="Continue testing larger contexts after SPILL / CPU_SPLIT.")
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SEC, help=f"Request timeout seconds (default: {DEFAULT_TIMEOUT_SEC}).")
    p.add_argument("--startup-timeout", type=float, default=DEFAULT_STARTUP_TIMEOUT_SEC, help=f"Server load timeout seconds (default: {DEFAULT_STARTUP_TIMEOUT_SEC}).")
    p.add_argument("--sample-interval", type=float, default=DEFAULT_SAMPLE_INTERVAL_SEC, help=f"Peak VRAM sample interval seconds (default: {DEFAULT_SAMPLE_INTERVAL_SEC}).")
    p.add_argument("--gpu", type=str, default=None, help="Select specific GPU (e.g. amd:card1, nvidia:0, 7900, 3060).")
    p.add_argument("--json", dest="json_out", type=str, default=None, help="Save results to JSON file.")
    p.add_argument("--markdown", "--md", dest="markdown_out", nargs="?", const="-", default=None, help="Emit Markdown report (optional file path, or stdout).")
    p.add_argument("--markdown-from", type=str, default=None, help="Convert an existing JSON report to Markdown.")
    p.add_argument("--compare", nargs=2, metavar=("REPORT_A", "REPORT_B"), default=None, help="Compare two JSON reports side-by-side.")
    p.add_argument("--summary", nargs="?", const=".", default=None, metavar="DIR", help="Summarize all vramfit JSON reports in a directory.")
    p.add_argument("--find-max", action="store_true", help="Binary search for maximum safe context length.")
    p.add_argument("--min-ctx", type=int, default=2048, help="Lower bound for --find-max (default: 2048).")
    p.add_argument("--max-ctx", type=int, default=65536, help="Upper bound for --find-max (default: 65536).")
    p.add_argument("--ctx-step", type=int, default=1024, help="Granularity step for --find-max (default: 1024).")
    p.add_argument("--no-warmup", action="store_true", help="Skip the short pre-benchmark warmup request.")
    p.add_argument("--no-think", action="store_true", help="Send think:false for Ollama reasoning models (e.g. qwen3).")
    p.add_argument("--unload-after", action="store_true", help="Unload Ollama model from VRAM (keep_alive=0) when finished.")
    p.add_argument("--force-local-gpu", action="store_true", help="Measure local GPU VRAM even when --url points to a remote host.")
    p.add_argument("--runs", type=int, default=1, help="Timed runs per step for median throughput (1-10, default: 1).")
    p.add_argument("--jsonl-events", action="store_true", help="Emit machine-readable JSONL progress events on stdout.")
    p.add_argument("--debug", action="store_true", help="Enable structured debug logging to stderr.")
    p.add_argument("--version", action="version", version=f"vramfit {__version__}")
    return p


def print_hardware_banner(
    gpus: list[GpuDevice],
    selected: GpuDevice | None,
    ram: RamSnapshot | None,
    vram_limit: float,
) -> None:
    print("=" * 78)
    print(f"vramfit v{__version__} — Local LLM Context & KV-Cache Profiler")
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
            sens_parts.append(f"GPU {snap.gpu_util_pct:.0f}%")
        sens_str = f" | {' · '.join(sens_parts)}" if sens_parts else ""
        limit_gb = (selected.vram_total * (vram_limit / 100.0)) / GIB
        print(
            f"GPU      : {selected.name} [{selected.id}] "
            f"({fmt_gb(selected.vram_total)} VRAM, idle: {used_str}{gtt_str}{sens_str})"
        )
        print(f"Limit    : {vram_limit:.0f}% ({limit_gb:.2f} GB)")
        if len(gpus) > 1:
            others = ", ".join(f"{g.id} ({fmt_gb(g.vram_total)})" for g in gpus if g.id != selected.id)
            print(f"Other GPU: {others}")
    else:
        print("GPU      : No supported VRAM sensor found (measuring RAM & speed only)")

    if ram is not None:
        print(f"RAM      : {fmt_gb(ram.total)} total | {fmt_gb(ram.used)} used | {fmt_gb(ram.available)} free")
    print("-" * 78)


def main(argv: list[str] | None = None) -> int:
    configure_stdio_utf8()
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.debug:
        logging.basicConfig(
            level=logging.DEBUG,
            format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
            stream=sys.stderr,
        )

    if not (1 <= args.runs <= 10):
        print("[ERROR] --runs must be between 1 and 10.", file=sys.stderr)
        return 2

    if args.compare:
        return run_compare_reports(args.compare[0], args.compare[1])
    if args.summary is not None:
        return run_summary_reports(args.summary)
    if args.markdown_from:
        p_in = Path(args.markdown_from)
        if not p_in.is_file():
            print(f"[ERROR] JSON report not found: {p_in}", file=sys.stderr)
            return 2
        print(format_markdown_report(json.loads(p_in.read_text(encoding="utf-8"))))
        return 0

    gpus = discover_gpus()
    try:
        gpu = select_gpu(gpus, args.gpu)
    except ValueError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

    ram = read_ram_snapshot()

    # Safeguard: don't mix local GPU VRAM with a remote server's throughput
    if args.url and not is_local_url(args.url) and not args.force_local_gpu and gpu is not None:
        log_msg(
            args,
            f"[WARN] Remote endpoint detected ({args.url}) — disabling local GPU VRAM monitoring (speed-only mode). "
            "Pass --force-local-gpu to override.",
        )
        gpu = None

    if not args.jsonl_events:
        print_hardware_banner(gpus, gpu, ram, args.vram_limit)

    if args.probe:
        if gpus:
            print("Detected GPUs:")
            for i, g in enumerate(gpus):
                snap = g.read()
                vram_u = fmt_gb(snap.vram_used) if snap else "-"
                gtt_u = fmt_gb(snap.gtt_used) if (snap and snap.gtt_used is not None) else "N/A"
                mark = "  <-- selected" if (gpu and g.id == gpu.id) else ""
                print(
                    f"  [{i}] {g.id:10s} | {g.name} | "
                    f"VRAM: {vram_u} / {fmt_gb(g.vram_total)} | GTT: {gtt_u}{mark}"
                )
        print(f"Recommended default contexts: {auto_contexts_for_gpu(gpu)}")
        procs = list_vram_processes(gpu, limit=5)
        if procs:
            print("Top VRAM Processes:")
            for proc in procs:
                print(f"  PID {proc.pid:<7d} | {proc.name:<22s} | {fmt_gb(proc.vram_bytes)}")
        return 0

    if not args.model and not args.url:
        args.url = DEFAULT_ENDPOINT
        log_msg(
            args,
            f"[INFO] Neither --model nor --url specified; using default endpoint ({args.url}).\n"
            "       For full (Context x KV-Cache) sweep: python3 bench.py --model /path/to/model.gguf",
        )

    if args.ctx:
        contexts = sorted({int(x.strip()) for x in args.ctx.split(",") if x.strip()})
    elif DEFAULT_CONTEXTS is not None:
        contexts = list(DEFAULT_CONTEXTS)
    else:
        contexts = auto_contexts_for_gpu(gpu)

    if not (0.05 <= args.fill_ratio <= 0.95):
        print("[ERROR] --fill-ratio must be between 0.05 and 0.95.", file=sys.stderr)
        return 2

    if args.find_max:
        if args.model:
            print("[WARN] --find-max currently supports --url mode; running standard Managed sweep.", file=sys.stderr)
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
    use_gtt_col = bool(gpu and (gpu.vendor == "amd" or (gpu.windows_luid is not None and not gpu.windows_unified)))
    if not args.jsonl_events:
        print_table(results, use_gtt_col=use_gtt_col, sweet_spot=sweet_spot)

        if sweet_spot is not None:
            print(
                f"★ Sweet Spot      : ctx={sweet_spot.context}, kv={sweet_spot.kv_cache} "
                f"(Peak {fmt_gb(sweet_spot.peak_vram_bytes)}, Prefill {fmt_tps(sweet_spot.prefill_tps)}, Gen {fmt_tps(sweet_spot.gen_tps)})"
            )
        if max_safe is not None and max_safe is not sweet_spot:
            print(
                f"◆ Max Safe Context: ctx={max_safe.context}, kv={max_safe.kv_cache} "
                f"(Peak {fmt_gb(max_safe.peak_vram_bytes)}, Gen {fmt_tps(max_safe.gen_tps)})"
            )
        if sweet_spot is None:
            print("[WARN] No test step completed within the configured safety thresholds.")

        if args.model and sweet_spot is not None and sweet_spot.kv_k and sweet_spot.kv_v:
            fa_part = f" -fa {args.flash_attn}" if args.flash_attn != "none" else ""
            extra_part = f" {args.extra_args}" if args.extra_args else ""
            quoted_model = (
                f'"{args.model}"' if platform.system() == "Windows" else shlex.quote(args.model)
            )
            print("\nRecommended llama-server command:")
            print(
                f"  {args.llama_server} -m {quoted_model} "
                f"-c {sweet_spot.context} -np 1 -ngl {args.gpu_layers} "
                f"-ctk {sweet_spot.kv_k} -ctv {sweet_spot.kv_v}{fa_part}{extra_part}"
            )

    payload = {
        "vramfit_version": __version__,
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
        log_msg(args, f"\n[INFO] JSON report saved: {out_path}")

    emit_event(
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
            log_msg(args, f"[INFO] Markdown report saved: {md_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
