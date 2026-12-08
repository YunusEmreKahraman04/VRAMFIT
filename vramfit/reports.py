"""Formatting, recommendations, Markdown export, report comparison, and directory summary."""

from __future__ import annotations

import json
import logging
import platform
import re
import sys
from pathlib import Path
from typing import Any, Protocol, TypeVar

from . import DEFAULT_FILL_RATIO, DEFAULT_MAX_TOKENS, DEFAULT_VRAM_LIMIT_PCT, GIB, REPO_URL, __version__

logger = logging.getLogger(__name__)


class ResultLike(Protocol):
    context: int
    kv_cache: str
    target_prompt_tokens: int
    actual_prompt_tokens: int | None
    base_vram_bytes: int | None
    peak_vram_bytes: int | None
    vram_peak_pct: float | None
    gtt_delta_bytes: int | None
    ram_delta_bytes: int | None
    prefill_tps: float | None
    gen_tps: float | None
    status: str
    note: str
    kv_k: str | None
    kv_v: str | None


_R = TypeVar("_R", bound=ResultLike)


def fmt_gb(n_bytes: int | None) -> str:
    if n_bytes is None:
        return "-"
    return f"{n_bytes / GIB:.2f} GB"


def fmt_delta_gb(n_bytes: int | None) -> str:
    if n_bytes is None:
        return "-"
    sign = "+" if n_bytes >= 0 else "-"
    return f"{sign}{abs(n_bytes) / GIB:.2f} GB"


def fmt_tps(val: float | None) -> str:
    if val is None:
        return "-"
    return f"{val:.0f} t/s" if val >= 100 else f"{val:.1f} t/s"


def parse_kv_spec(spec: str) -> tuple[str, str, str]:
    s = spec.strip()
    if "/" in s:
        k, v = [p.strip() for p in s.split("/", 1)]
    else:
        k, v = s, s
    return k, v, f"{k}/{v}"


def pick_recommendations(results: list[_R]) -> tuple[_R | None, _R | None]:
    """Return (sweet_spot, max_safe) among OK results."""
    ok_runs = [r for r in results if r.status == "OK"]
    if not ok_runs:
        return None, None

    kv_rank = {"f16": 4, "bf16": 4, "q8_0": 3, "q5_1": 2, "q5_0": 2, "q4_1": 1, "q4_0": 1}

    def score_key(r: _R) -> tuple[int, int, float]:
        k_score = kv_rank.get((r.kv_k or "").lower(), 0)
        v_score = kv_rank.get((r.kv_v or "").lower(), 0)
        return (r.context, k_score + v_score, r.gen_tps or 0.0)

    max_safe = max(ok_runs, key=score_key)
    valid_gens = [r.gen_tps for r in ok_runs if r.gen_tps is not None and r.gen_tps > 0]
    if not valid_gens:
        return max_safe, max_safe

    best_gen = max(valid_gens)
    fast_enough = [r for r in ok_runs if (r.gen_tps or 0.0) >= best_gen * 0.70]
    sweet_spot = max(fast_enough, key=score_key) if fast_enough else max_safe
    return sweet_spot, max_safe


def print_table(results: list[ResultLike], use_gtt_col: bool, sweet_spot: ResultLike | None) -> None:
    delta_header = "GTT Δ" if use_gtt_col else "RAM Δ"
    headers = [
        "Context",
        "KV-Cache",
        "Prompt",
        "Base VRAM",
        "Peak VRAM",
        "VRAM %",
        delta_header,
        "Prefill",
        "Gen",
        "Status",
    ]
    rows: list[list[str]] = []
    for r in results:
        delta_val = r.gtt_delta_bytes if use_gtt_col else r.ram_delta_bytes
        status_str = r.status
        if sweet_spot is not None and r is sweet_spot:
            status_str = f"{r.status} ★"
        elif r.note and r.status not in ("OK", "SKIPPED"):
            short_note = r.note if len(r.note) <= 38 else r.note[:35] + "..."
            status_str = f"{r.status} ({short_note})"
        elif r.note and r.status == "OK":
            status_str = f"OK ({r.note})"

        rows.append(
            [
                str(r.context),
                r.kv_cache,
                str(r.actual_prompt_tokens) if r.actual_prompt_tokens is not None else f"~{r.target_prompt_tokens}",
                fmt_gb(r.base_vram_bytes),
                fmt_gb(r.peak_vram_bytes),
                f"{r.vram_peak_pct:.1f}%" if r.vram_peak_pct is not None else "-",
                fmt_delta_gb(delta_val),
                fmt_tps(r.prefill_tps),
                fmt_tps(r.gen_tps),
                status_str,
            ]
        )

    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def fmt_row(cells: list[str]) -> str:
        out = []
        for i, cell in enumerate(cells):
            if i in (0, 2, 3, 4, 5, 6, 7, 8):
                out.append(cell.rjust(widths[i]))
            else:
                out.append(cell.ljust(widths[i]))
        return "  ".join(out)

    sep = "-" * len(fmt_row(headers))
    print()
    print(fmt_row(headers))
    print(sep)
    for row in rows:
        print(fmt_row(row))
    print(sep)


def format_markdown_report(payload: dict[str, Any]) -> str:
    gpu = payload.get("gpu") or {}
    gpu_name = gpu.get("name") or "Unknown GPU"
    vram_total = gpu.get("vram_total_bytes")
    vram_str = f"{vram_total / GIB:.1f} GB" if vram_total else "N/A"
    model = payload.get("model") or "local-model"
    mode = payload.get("mode") or "external"
    os_str = payload.get("os") or f"{platform.system()} {platform.release()}"
    is_amd = gpu.get("vendor") == "amd"
    delta_col = "GTT Δ" if is_amd else "RAM Δ"

    lines = [
        f"### `vramfit` Benchmark — `{model}`",
        "",
        f"- **GPU:** {gpu_name} ({vram_str} VRAM)",
        f"- **OS / Mode:** {os_str} · `{mode}`",
    ]
    cfg = payload.get("config") or {}
    if cfg.get("vram_limit_pct"):
        lines.append(
            f"- **Params:** fill={cfg.get('fill_ratio', DEFAULT_FILL_RATIO):.0%}, "
            f"max_tokens={cfg.get('max_tokens', DEFAULT_MAX_TOKENS)}, "
            f"vram_limit={cfg.get('vram_limit_pct', DEFAULT_VRAM_LIMIT_PCT):.0f}%"
        )
    lines.append("")
    lines.append(f"| Context | KV-Cache | Prompt | Peak VRAM | VRAM % | {delta_col} | Prefill | Gen | Status |")
    lines.append("|---:|---|---:|---:|---:|---:|---:|---:|---|")

    sw = payload.get("sweet_spot") or {}
    for r in payload.get("results") or []:
        is_sweet = (
            sw
            and r.get("status") == "OK"
            and r.get("context") == sw.get("context")
            and r.get("kv_cache") == sw.get("kv_cache")
        )
        delta_val = r.get("gtt_delta_bytes") if is_amd else r.get("ram_delta_bytes")
        st = "**OK ★**" if is_sweet else f"`{r.get('status', '-')}`"
        prompt_s = str(r["actual_prompt_tokens"]) if r.get("actual_prompt_tokens") is not None else f"~{r.get('target_prompt_tokens', '-')}"
        pct_s = f"{r['vram_peak_pct']:.1f}%" if r.get("vram_peak_pct") is not None else "-"
        lines.append(
            f"| {r['context']} | `{r.get('kv_cache', '-')}` | {prompt_s} | "
            f"{fmt_gb(r.get('peak_vram_bytes'))} | {pct_s} | {fmt_delta_gb(delta_val)} | "
            f"{fmt_tps(r.get('prefill_tps'))} | {fmt_tps(r.get('gen_tps'))} | {st} |"
        )

    lines.append("")
    if sw:
        lines.append(
            f"**★ Sweet Spot:** `ctx={sw['context']}`, `kv={sw.get('kv_cache')}` "
            f"— Peak **{fmt_gb(sw.get('peak_vram_bytes'))}**, "
            f"Prefill **{fmt_tps(sw.get('prefill_tps'))}**, Gen **{fmt_tps(sw.get('gen_tps'))}**"
        )
    mx = payload.get("max_safe")
    if mx and sw and mx.get("context") != sw.get("context"):
        lines.append(
            f"**◆ Max Safe Context:** `ctx={mx['context']}` "
            f"— Peak **{fmt_gb(mx.get('peak_vram_bytes'))}**, Gen **{fmt_tps(mx.get('gen_tps'))}**"
        )
    lines.append("")
    lines.append(f"*Measured with [vramfit]({REPO_URL}) v{payload.get('vramfit_version', __version__)}*")
    return "\n".join(lines)


def run_compare_reports(path_a: str, path_b: str) -> int:
    pa, pb = Path(path_a), Path(path_b)
    for p in (pa, pb):
        if not p.is_file():
            print(f"[ERROR] JSON report not found: {p}", file=sys.stderr)
            return 2

    da = json.loads(pa.read_text(encoding="utf-8"))
    db = json.loads(pb.read_text(encoding="utf-8"))

    def label_for(path: Path, data: dict[str, Any]) -> str:
        gpu = (data.get("gpu") or {}).get("name") or "GPU?"
        model = data.get("model") or path.stem
        return f"{path.name} ({model} | {gpu})"

    print("=" * 92)
    print("vramfit — Report Comparison")
    print("=" * 92)
    print(f"A : {label_for(pa, da)}")
    print(f"B : {label_for(pb, db)}")
    print("-" * 92)

    res_a = da.get("results") or []
    res_b = db.get("results") or []
    kvs_a = {r.get("kv_cache") for r in res_a}
    kvs_b = {r.get("kv_cache") for r in res_b}
    pair_by_ctx_only = len(kvs_a) <= 1 and len(kvs_b) <= 1

    def make_key(r: dict[str, Any]) -> tuple[Any, ...]:
        return (int(r["context"]),) if pair_by_ctx_only else (int(r["context"]), str(r.get("kv_cache", "")))

    map_a = {make_key(r): r for r in res_a}
    map_b = {make_key(r): r for r in res_b}
    all_keys = sorted(set(map_a.keys()) | set(map_b.keys()))

    headers = [
        "Context" if pair_by_ctx_only else "Ctx / KV",
        "A Peak",
        "B Peak",
        "Δ VRAM",
        "A Prefill",
        "B Prefill",
        "A Gen",
        "B Gen",
        "Δ Gen %",
        "Status (A → B)",
    ]
    rows: list[list[str]] = []
    for key in all_keys:
        ra = map_a.get(key)
        rb = map_b.get(key)
        va = ra.get("peak_vram_bytes") if ra else None
        vb = rb.get("peak_vram_bytes") if rb else None
        dv = (vb - va) if (va is not None and vb is not None) else None
        ga = ra.get("gen_tps") if ra else None
        gb = rb.get("gen_tps") if rb else None
        dg = f"{((gb - ga) / ga) * 100.0:+.1f}%" if (ga and gb) else "-"
        sa = ra.get("status", "-") if ra else "-"
        sb = rb.get("status", "-") if rb else "-"
        key_label = str(key[0]) if pair_by_ctx_only else f"{key[0]} ({key[1]})"
        rows.append(
            [
                key_label,
                fmt_gb(va),
                fmt_gb(vb),
                fmt_delta_gb(dv),
                fmt_tps(ra.get("prefill_tps") if ra else None),
                fmt_tps(rb.get("prefill_tps") if rb else None),
                fmt_tps(ga),
                fmt_tps(gb),
                dg,
                f"{sa} → {sb}",
            ]
        )

    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def fmt_row(cells: list[str]) -> str:
        return "  ".join(
            cell.rjust(widths[i]) if i < len(cells) - 1 else cell.ljust(widths[i])
            for i, cell in enumerate(cells)
        )

    sep = "-" * len(fmt_row(headers))
    print(fmt_row(headers))
    print(sep)
    for row in rows:
        print(fmt_row(row))
    print(sep)

    for tag, d in (("A", da), ("B", db)):
        sw = d.get("sweet_spot")
        if sw:
            print(
                f"★ {tag} Sweet Spot: ctx={sw['context']}, kv={sw['kv_cache']} "
                f"(Peak {fmt_gb(sw.get('peak_vram_bytes'))}, Gen {fmt_tps(sw.get('gen_tps'))})"
            )
    return 0


def run_summary_reports(directory: str) -> int:
    root = Path(directory).expanduser()
    if not root.is_dir():
        print(f"[ERROR] Directory not found: {root}", file=sys.stderr)
        return 2

    files = sorted(root.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)
    entries: list[list[str]] = []
    for p in files:
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if "results" not in d:
                continue
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            logger.debug("Skipping unreadable JSON file %s: %s", p, exc)
            continue
        gpu_name = (d.get("gpu") or {}).get("name") or "-"
        m = re.search(r"\[([^\]]+)\]", gpu_name)
        gpu_short = m.group(1).split("/")[0].strip() if m else gpu_name[:24]
        sw = d.get("sweet_spot") or {}
        mx = d.get("max_safe") or {}
        entries.append(
            [
                p.name,
                gpu_short,
                str(d.get("model") or p.stem),
                str(sw.get("kv_cache") or "-"),
                str(sw.get("context") or "-"),
                str(mx.get("context") or "-"),
                fmt_gb(sw.get("peak_vram_bytes")),
                fmt_tps(sw.get("prefill_tps")),
                fmt_tps(sw.get("gen_tps")),
            ]
        )

    if not entries:
        print(f"[INFO] No vramfit JSON reports found in {root}")
        return 0

    headers = ["File", "GPU", "Model", "KV", "Sweet Ctx", "Max Ctx", "Peak VRAM", "Prefill", "Gen"]
    widths = [len(h) for h in headers]
    for row in entries:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def fmt_row(cells: list[str]) -> str:
        return "  ".join(
            cell.rjust(widths[i]) if i >= 4 else cell.ljust(widths[i])
            for i, cell in enumerate(cells)
        )

    sep = "-" * len(fmt_row(headers))
    print(f"\nvramfit — Summary ({root.resolve()})")
    print(sep)
    print(fmt_row(headers))
    print(sep)
    for row in entries:
        print(fmt_row(row))
    print(sep)
    return 0
