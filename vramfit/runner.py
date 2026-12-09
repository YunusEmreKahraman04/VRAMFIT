"""Benchmark execution engine: ExternalRunner, Managed llama-server mode, and --find-max."""

from __future__ import annotations

import argparse
import http.client
import json
import logging
import platform
import shlex
import shutil
import signal
import statistics
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from . import MIB
from .backends import (
    LlamaServerManager,
    TokenCalibrator,
    detect_endpoint_model_name,
    detect_flash_attn_style,
    is_ollama_endpoint,
    looks_like_oom,
    pick_free_port,
    query_ollama_ps,
    run_chat_completion_stream,
    run_ollama_chat_stream,
    unload_ollama_model,
)
from .hardware import GpuDevice, MemorySampler, read_ram_snapshot
from .reports import fmt_gb, fmt_tps

logger = logging.getLogger(__name__)


@dataclass
class BenchResult:
    context: int
    kv_cache: str
    target_prompt_tokens: int
    actual_prompt_tokens: int | None = None
    generated_tokens: int | None = None
    idle_vram_bytes: int | None = None
    base_vram_bytes: int | None = None
    peak_vram_bytes: int | None = None
    vram_delta_bytes: int | None = None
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
    runs: int = 1
    timing_source: str = ""
    status: str = "OK"  # OK | SPILL | CPU_SPLIT | CAPPED | TRUNCATED | LIMIT | OOM | TIMEOUT | ERROR | SKIPPED
    note: str = ""
    kv_k: str | None = None
    kv_v: str | None = None


def aggregate_step_runs(samples: list[BenchResult]) -> BenchResult:
    """Aggregate repeated runs for a single step using median throughput and worst-case memory/thermal peaks."""
    if len(samples) == 1:
        return samples[0]
    for s in samples:
        if s.status != "OK":
            s.runs = len(samples)
            return s

    base = samples[-1]
    pre_vals = [s.prefill_tps for s in samples if s.prefill_tps is not None]
    gen_vals = [s.gen_tps for s in samples if s.gen_tps is not None]
    ttft_vals = [s.ttft_sec for s in samples if s.ttft_sec is not None]
    tot_vals = [s.total_sec for s in samples if s.total_sec is not None]
    peak_vrams = [s.peak_vram_bytes for s in samples if s.peak_vram_bytes is not None]
    gtt_deltas = [s.gtt_delta_bytes for s in samples if s.gtt_delta_bytes is not None]
    ram_deltas = [s.ram_delta_bytes for s in samples if s.ram_delta_bytes is not None]
    temps = [s.peak_temp_c for s in samples if s.peak_temp_c is not None]
    powers = [s.peak_power_w for s in samples if s.peak_power_w is not None]

    base.prefill_tps = statistics.median(pre_vals) if pre_vals else base.prefill_tps
    base.gen_tps = statistics.median(gen_vals) if gen_vals else base.gen_tps
    base.ttft_sec = statistics.median(ttft_vals) if ttft_vals else base.ttft_sec
    base.total_sec = statistics.median(tot_vals) if tot_vals else base.total_sec
    if peak_vrams:
        base.peak_vram_bytes = max(peak_vrams)
        if base.vram_total_bytes:
            base.vram_peak_pct = (base.peak_vram_bytes / base.vram_total_bytes) * 100.0
        if base.idle_vram_bytes is not None:
            base.vram_delta_bytes = base.peak_vram_bytes - base.idle_vram_bytes
    if gtt_deltas:
        base.gtt_delta_bytes = max(gtt_deltas)
    if ram_deltas:
        base.ram_delta_bytes = max(ram_deltas)
    if temps:
        base.peak_temp_c = max(temps)
    if powers:
        base.peak_power_w = max(powers)
    base.runs = len(samples)
    return base


def log_msg(args: argparse.Namespace, msg: str) -> None:
    stream = sys.stderr if getattr(args, "jsonl_events", False) else sys.stdout
    print(msg, file=stream, flush=True)


def emit_event(args: argparse.Namespace, event: str, **payload: Any) -> None:
    if not getattr(args, "jsonl_events", False):
        return
    print(json.dumps({"event": event, **payload}, ensure_ascii=True), flush=True)


def _check_early_eos_note(res: BenchResult, max_tokens: int) -> None:
    if (
        res.status == "OK"
        and res.generated_tokens is not None
        and max_tokens >= 32
        and res.generated_tokens < max(8, int(max_tokens * 0.25))
    ):
        extra = f"short output ({res.generated_tokens}/{max_tokens} tok)"
        res.note = f"{res.note}; {extra}" if res.note else extra


def evaluate_step_safety(
    res: BenchResult,
    vram_limit_pct: float,
    gtt_spill_mb: float,
    ram_spill_mb: float,
    gen_drop_pct: float,
    baseline_gen_tps: float | None,
    stop_on_spill: bool,
) -> bool:
    if res.status in ("OOM", "TIMEOUT", "ERROR", "LIMIT"):
        return True

    if res.vram_peak_pct is not None and res.vram_peak_pct >= vram_limit_pct:
        res.status = "LIMIT"
        res.note = f"VRAM >= {vram_limit_pct:.0f}%"
        return True

    if res.gtt_delta_bytes is not None and res.gtt_delta_bytes >= int(gtt_spill_mb * MIB):
        res.status = "SPILL"
        res.note = f"GTT +{res.gtt_delta_bytes / MIB:.0f} MiB"
        return stop_on_spill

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


def run_managed_mode(
    args: argparse.Namespace,
    gpu: GpuDevice | None,
    contexts: list[int],
    kv_specs: list[tuple[str, str, str]],
) -> list[BenchResult]:
    llama_bin = shutil.which(args.llama_server) or args.llama_server
    if not Path(llama_bin).exists() and shutil.which(llama_bin) is None:
        print(
            f"[ERROR] llama-server not found: '{args.llama_server}'\n"
            "  - Pass --llama-server /full/path/to/llama-server if it is not in PATH.\n"
            "  - Or profile a running server with --url http://127.0.0.1:11434",
            file=sys.stderr,
        )
        sys.exit(2)

    model_path = str(Path(args.model).expanduser())
    if not Path(model_path).is_file():
        print(f"[ERROR] Model file not found: {model_path}", file=sys.stderr)
        sys.exit(2)

    extra_args = shlex.split(args.extra_args, posix=(platform.system() != "Windows")) if args.extra_args else []
    fa_style = detect_flash_attn_style(llama_bin)

    idle_gpu = gpu.read() if gpu else None
    idle_ram = read_ram_snapshot()
    idle_vram = idle_gpu.vram_used if idle_gpu else None
    idle_gtt = idle_gpu.gtt_used if idle_gpu else None
    idle_ram_used = idle_ram.used if idle_ram else None

    results: list[BenchResult] = []
    active_server: LlamaServerManager | None = None

    def _cleanup_handler(_signum: int, _frame: Any) -> None:
        print("\n[INFO] Interrupted, stopping llama-server...", file=sys.stderr)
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
                    res.note = "Skipped after previous limit/error"
                    results.append(res)
                    emit_event(args, "step_done", result=asdict(res))
                    continue

                log_msg(args, f"→ Testing ctx={ctx}, kv={kv_label} (target prompt ~{target_prompt} tok)...")
                emit_event(args, "step_start", ctx=ctx, kv_cache=kv_label, target_prompt_tokens=target_prompt)

                server_port = int(args.port) if int(args.port) > 0 else pick_free_port()
                server = LlamaServerManager(
                    binary=llama_bin,
                    model_path=model_path,
                    port=server_port,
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
                    ok, msg = server.start_and_wait(args.startup_timeout)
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
                        emit_event(args, "step_done", result=asdict(res))
                        tier_stopped = True
                        log_msg(args, f"   ✗ {res.status}: {res.note}")
                        continue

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
                            res.note = f"Post-load VRAM {base_pct:.1f}% >= {args.vram_limit:.0f}%"
                            results.append(res)
                            emit_event(args, "step_done", result=asdict(res))
                            tier_stopped = True
                            log_msg(args, f"   ✗ {res.status}: {res.note}")
                            continue

                    calibrator = TokenCalibrator(server.base_url)
                    calibrator.calibrate_if_possible()

                    if not getattr(args, "no_warmup", False):
                        run_chat_completion_stream(
                            base_url=server.base_url,
                            prompt="Reply with the word ready.",
                            max_tokens=8,
                            model_name=Path(model_path).name,
                            timeout=min(float(args.timeout), 60.0),
                            send_cache_prompt_false=True,
                        )

                    n_runs = max(1, int(getattr(args, "runs", 1)))
                    run_samples: list[BenchResult] = []
                    for _run_idx in range(n_runs):
                        step_r = BenchResult(
                            context=ctx,
                            kv_cache=kv_label,
                            target_prompt_tokens=target_prompt,
                            idle_vram_bytes=idle_vram,
                            base_vram_bytes=res.base_vram_bytes,
                            vram_total_bytes=gpu.vram_total if gpu else None,
                            kv_k=kv_k,
                            kv_v=kv_v,
                        )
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

                        step_r.actual_prompt_tokens = metrics.prompt_tokens
                        step_r.generated_tokens = metrics.completion_tokens
                        step_r.prefill_tps = metrics.prefill_tps
                        step_r.gen_tps = metrics.gen_tps
                        step_r.ttft_sec = metrics.ttft_sec
                        step_r.total_sec = metrics.total_sec
                        step_r.timing_source = metrics.timing_source

                        if peak.peak_vram is not None and gpu is not None:
                            step_r.peak_vram_bytes = peak.peak_vram
                            step_r.vram_peak_pct = (peak.peak_vram / gpu.vram_total) * 100.0
                            if idle_vram is not None:
                                step_r.vram_delta_bytes = peak.peak_vram - idle_vram
                        if idle_gtt is not None and peak.peak_gtt is not None:
                            step_r.gtt_delta_bytes = peak.peak_gtt - idle_gtt
                        if idle_ram_used is not None and peak.peak_ram is not None:
                            step_r.ram_delta_bytes = peak.peak_ram - idle_ram_used
                        step_r.peak_temp_c = peak.peak_temp_c
                        step_r.peak_power_w = peak.peak_power_w

                        if metrics.error_message:
                            combined = metrics.error_message + "\n" + server.recent_logs(10)
                            if looks_like_oom(combined):
                                step_r.status = "OOM"
                            elif metrics.error_message.startswith("TIMEOUT"):
                                step_r.status = "TIMEOUT"
                            else:
                                step_r.status = "ERROR"
                            step_r.note = metrics.error_message
                            run_samples.append(step_r)
                            break

                        # Evaluate safety per-run so --runs > 1 stops immediately on LIMIT/SPILL
                        if tier_baseline_gen is None and step_r.gen_tps is not None and step_r.gen_tps > 0:
                            tier_baseline_gen = step_r.gen_tps
                        sample_stop = evaluate_step_safety(
                            res=step_r,
                            vram_limit_pct=args.vram_limit,
                            gtt_spill_mb=args.gtt_spill_mb,
                            ram_spill_mb=args.ram_spill_mb,
                            gen_drop_pct=args.gen_drop_pct,
                            baseline_gen_tps=tier_baseline_gen,
                            stop_on_spill=not args.no_stop_on_spill,
                        )
                        run_samples.append(step_r)
                        if sample_stop or step_r.status != "OK":
                            tier_stopped = sample_stop or step_r.status in ("OOM", "TIMEOUT", "ERROR", "LIMIT")
                            break

                    res = aggregate_step_runs(run_samples)
                    if res.status in ("OOM", "TIMEOUT", "ERROR", "LIMIT"):
                        tier_stopped = True
                    else:
                        if tier_baseline_gen is None and res.gen_tps is not None and res.gen_tps > 0:
                            tier_baseline_gen = res.gen_tps
                        tier_stopped = evaluate_step_safety(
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
                    emit_event(args, "step_done", result=asdict(res))
                    mark = "✓" if res.status == "OK" else "✗"
                    log_msg(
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
    """Stateful runner preserving calibrator, idle GTT/RAM baseline, and gen baseline across steps."""

    def __init__(self, args: argparse.Namespace, gpu: GpuDevice | None) -> None:
        self.args = args
        self.gpu = gpu
        self.base_url = args.url.rstrip("/")
        self.use_ollama = args.backend == "ollama" or (
            args.backend == "auto" and is_ollama_endpoint(self.base_url)
        )
        self.model_name = args.model_name or detect_endpoint_model_name(self.base_url) or "local-model"
        backend_label = (
            "Ollama native (/api/chat, num_ctx active)"
            if self.use_ollama
            else "OpenAI-compatible (/v1/chat/completions)"
        )
        log_msg(args, f"[Endpoint] {self.base_url} | Backend: {backend_label} | Model: {self.model_name}")

        idle_gpu = gpu.read() if gpu else None
        idle_ram = read_ram_snapshot()
        self.base_vram = idle_gpu.vram_used if idle_gpu else None
        self.base_gtt = idle_gpu.gtt_used if idle_gpu else None
        self.base_ram = idle_ram.used if idle_ram else None

        if idle_gpu is not None and idle_gpu.vram_total > 0:
            idle_pct = (idle_gpu.vram_used / idle_gpu.vram_total) * 100.0
            if idle_pct >= 30.0:
                log_msg(
                    args,
                    f"[WARN] GPU VRAM is already {idle_pct:.1f}% occupied ({fmt_gb(idle_gpu.vram_used)}) before benchmark; "
                    "Peak VRAM includes pre-existing apps/models.",
                )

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
        log_msg(self.args, "→ Sending warmup request (avoiding cold-start bias)...")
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
        except (OSError, http.client.HTTPException, TimeoutError) as exc:
            logger.debug("Warmup request failed (continuing): %s", exc)

    def _run_once(self, ctx: int, kv_lbl: str, target_prompt: int) -> tuple[BenchResult, bool]:
        args = self.args
        res = BenchResult(
            context=ctx,
            kv_cache=kv_lbl,
            target_prompt_tokens=target_prompt,
            idle_vram_bytes=self.base_vram,
            base_vram_bytes=self.base_vram,
            vram_total_bytes=self.gpu.vram_total if self.gpu else None,
        )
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
            if self.base_vram is not None:
                res.vram_delta_bytes = peak.peak_vram - self.base_vram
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
            if looks_like_oom(metrics.error_message):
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
            stopped = evaluate_step_safety(
                res=res,
                vram_limit_pct=args.vram_limit,
                gtt_spill_mb=args.gtt_spill_mb,
                ram_spill_mb=args.ram_spill_mb,
                gen_drop_pct=args.gen_drop_pct,
                baseline_gen_tps=self.baseline_gen,
                stop_on_spill=not args.no_stop_on_spill,
            )
            if res.status == "OK" and res.gpu_split_pct is not None and res.gpu_split_pct < 98.0:
                res.status = "CPU_SPLIT"
                res.note = f"Ollama {res.gpu_split_pct:.0f}% GPU / {100.0 - res.gpu_split_pct:.0f}% CPU"
                stopped = not args.no_stop_on_spill
            if (
                res.status == "OK"
                and res.reported_context_length is not None
                and 0 < res.reported_context_length < ctx
            ):
                res.status = "CAPPED"
                res.note = f"Server capped context at {res.reported_context_length} (requested {ctx})"
                stopped = True
            if (
                res.status == "OK"
                and target_prompt >= 1000
                and res.actual_prompt_tokens is not None
                and res.actual_prompt_tokens < int(target_prompt * 0.65)
            ):
                res.status = "TRUNCATED"
                res.note = f"Server truncated prompt ({res.actual_prompt_tokens} < {target_prompt})"
                stopped = True

            _check_early_eos_note(res, args.max_tokens)
        return res, stopped

    def run_step(self, ctx: int) -> tuple[BenchResult, bool]:
        args = self.args
        kv_lbl = args.kv_label if args.kv_label != "server" else ("ollama" if self.use_ollama else "server")
        target_prompt = max(64, int(ctx * args.fill_ratio))
        n_runs = max(1, int(getattr(args, "runs", 1)))
        run_tag = f", runs={n_runs}" if n_runs > 1 else ""

        log_msg(args, f"→ Testing ctx={ctx} (target prompt ~{target_prompt} tok{run_tag})...")
        emit_event(args, "step_start", ctx=ctx, kv_cache=kv_lbl, target_prompt_tokens=target_prompt)

        samples: list[BenchResult] = []
        stopped = False
        for _ in range(n_runs):
            sample, stopped = self._run_once(ctx, kv_lbl, target_prompt)
            samples.append(sample)
            if sample.status != "OK":
                break

        res = aggregate_step_runs(samples)
        emit_event(args, "step_done", result=asdict(res))
        mark = "✓" if res.status == "OK" else "✗"
        log_msg(
            args,
            f"   {mark} {res.status} | Peak: {fmt_gb(res.peak_vram_bytes)} "
            f"({f'{res.vram_peak_pct:.1f}%' if res.vram_peak_pct is not None else '-'}) | "
            f"Prefill: {fmt_tps(res.prefill_tps)} | Gen: {fmt_tps(res.gen_tps)}"
            + (f" | {res.note}" if res.note and res.status != "OK" else ""),
        )
        return res, stopped


    def cleanup(self) -> None:
        if self.use_ollama and getattr(self.args, "unload_after", False):
            log_msg(self.args, f"[INFO] Unloading Ollama model '{self.model_name}' from VRAM (--unload-after)...")
            unload_ollama_model(self.base_url, self.model_name)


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

    try:
        for ctx in contexts:
            if stopped:
                res = BenchResult(
                    context=ctx,
                    kv_cache=kv_lbl,
                    target_prompt_tokens=max(64, int(ctx * args.fill_ratio)),
                    idle_vram_bytes=runner.base_vram,
                    base_vram_bytes=runner.base_vram,
                    vram_total_bytes=gpu.vram_total if gpu else None,
                    status="SKIPPED",
                    note="Skipped after previous limit/error",
                )
                results.append(res)
                emit_event(args, "step_done", result=asdict(res))
                continue

            res, stopped = runner.run_step(ctx)
            results.append(res)
    finally:
        runner.cleanup()

    return results


def run_find_max_external(args: argparse.Namespace, gpu: GpuDevice | None) -> list[BenchResult]:
    step = max(256, int(args.ctx_step))
    lo = max(512, (args.min_ctx // step) * step)
    hi = max(lo, (args.max_ctx // step) * step)
    log_msg(args, f"[--find-max] Binary search: {lo} .. {hi} (step: {step} tokens)")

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

    try:
        r_lo = probe(lo)
        if r_lo.status != "OK":
            return [r_lo]
        best_ok = lo

        r_hi = probe(hi)
        if r_hi.status == "OK":
            return [tested[k] for k in sorted(tested.keys())]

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

        log_msg(args, f"[--find-max] Maximum safe context: {best_ok} (±{step} tok)")
        return [tested[k] for k in sorted(tested.keys())]
    finally:
        runner.cleanup()
