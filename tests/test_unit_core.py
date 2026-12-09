#!/usr/bin/env python3
"""Unit tests covering hardware parsers, coordinate clamping, median aggregation, and edge cases."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from vramfit import GIB, MIB  # noqa: E402
from vramfit.backends import is_local_url, pick_free_port  # noqa: E402
from vramfit.hardware import (  # noqa: E402
    GpuDevice,
    GpuSnapshot,
    VramProcess,
    discover_gpus,
    format_luid_tag,
    merge_ollama_vram_processes,
    parse_drm_fdinfo_vram,
    parse_nvidia_compute_apps,
    parse_nvidia_smi_csv_line,
    parse_windows_pdh_gpu_processes,
    parse_windows_pdh_gpu_snapshot,
    read_amd_sysfs_dir,
    select_gpu,
    vendor_from_pci_id,
)
from vramfit.hud_common import (  # noqa: E402
    AlertEvaluator,
    IdleUnloadTracker,
    build_bench_cmd,
    build_bench_env,
    build_recommended_command,
    clamp_position,
    default_reports_dir,
    format_mini_table,
    render_sparkline,
    resolve_cli_invocation,
)
from vramfit.hud_controller import HudController  # noqa: E402
from vramfit.hud_graphics import render_sparkline_rgba, render_vram_bar_rgba, rgba_to_ppm  # noqa: E402
from vramfit.runner import BenchResult, aggregate_step_runs  # noqa: E402


class TestHardwareParsers(unittest.TestCase):
    def test_nvidia_csv_full_and_partial_fields(self) -> None:
        snap = parse_nvidia_smi_csv_line("6144, 1850, 72, 68, 118.5")
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(snap.vram_total, 6144 * MIB)
        self.assertEqual(snap.vram_used, 1850 * MIB)
        self.assertEqual(snap.gpu_util_pct, 72.0)
        self.assertEqual(snap.temp_c, 68.0)
        self.assertEqual(snap.power_w, 118.5)

        # Laptop drivers sometimes return [N/A] for power draw
        snap_na = parse_nvidia_smi_csv_line("6144, 512, 5, 44, [N/A]")
        self.assertIsNotNone(snap_na)
        assert snap_na is not None
        self.assertIsNone(snap_na.power_w)
        self.assertEqual(snap_na.temp_c, 44.0)

        # Malformed or invalid inputs return None safely
        self.assertIsNone(parse_nvidia_smi_csv_line(""))
        self.assertIsNone(parse_nvidia_smi_csv_line("0, 100"))
        self.assertIsNone(parse_nvidia_smi_csv_line("bad, data"))

    def test_amd_sysfs_and_hwmon_parser(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dev = Path(tmp)
            (dev / "mem_info_vram_total").write_text(str(20 * GIB), encoding="utf-8")
            (dev / "mem_info_vram_used").write_text(str(2 * GIB), encoding="utf-8")
            (dev / "mem_info_gtt_total").write_text(str(16 * GIB), encoding="utf-8")
            (dev / "mem_info_gtt_used").write_text(str(128 * MIB), encoding="utf-8")
            (dev / "gpu_busy_percent").write_text("37\n", encoding="utf-8")
            hw = dev / "hwmon" / "hwmon0"
            hw.mkdir(parents=True)
            (hw / "temp1_input").write_text("45000\n", encoding="utf-8")
            (hw / "power1_average").write_text("42500000\n", encoding="utf-8")

            snap = read_amd_sysfs_dir(dev)
            self.assertIsNotNone(snap)
            assert snap is not None
            self.assertEqual(snap.vram_total, 20 * GIB)
            self.assertEqual(snap.vram_used, 2 * GIB)
            self.assertEqual(snap.gtt_used, 128 * MIB)
            self.assertEqual(snap.gpu_util_pct, 37.0)
            self.assertEqual(snap.temp_c, 45.0)
            self.assertEqual(snap.power_w, 42.5)

            # Fallback to power1_input when power1_average is absent
            (hw / "power1_average").unlink()
            (hw / "power1_input").write_text("31000000\n", encoding="utf-8")
            snap2 = read_amd_sysfs_dir(dev)
            assert snap2 is not None
            self.assertEqual(snap2.power_w, 31.0)

    def test_select_gpu_prefers_discrete_and_rejects_unknown(self) -> None:
        gpus = [
            GpuDevice(id="amd:card1", vendor="amd", name="Radeon RX 7900 XT", vram_total=20 * GIB),
            GpuDevice(id="amd:card2", vendor="amd", name="Radeon 610M", vram_total=512 * MIB),
        ]
        self.assertEqual(select_gpu(gpus, None).id, "amd:card1")  # type: ignore[union-attr]
        self.assertEqual(select_gpu(gpus, "610m").id, "amd:card2")  # type: ignore[union-attr]
        with self.assertRaises(ValueError):
            select_gpu(gpus, "rtx4090")
        self.assertIsNone(select_gpu([], None))
        with self.assertRaises(ValueError):
            select_gpu([], "rtx4090")

    def test_windows_dxgi_luid_and_pdh_parsers(self) -> None:
        self.assertEqual(vendor_from_pci_id(0x1002), "amd")
        self.assertEqual(vendor_from_pci_id(0x10DE), "nvidia")
        self.assertEqual(vendor_from_pci_id(0x8086), "intel")
        self.assertEqual(vendor_from_pci_id(0x1234), "gpu")

        luid = format_luid_tag(0, 0x12A3B)
        self.assertEqual(luid, "luid_0x00000000_0x00012a3b")

        # Case-insensitive LUID matching, engine max across engines (sum per engine across PIDs)
        ded_items = [
            ("luid_0x00000000_0x00012A3B_phys_0", float(9 * GIB)),
            ("luid_0x00000000_0x000000FF_phys_0", float(512 * MIB)),
        ]
        shared_items = [
            ("luid_0x00000000_0x00012A3B_phys_0", float(768 * MIB)),
        ]
        engine_items = [
            ("pid_100_luid_0x00000000_0x00012A3B_phys_0_eng_0_engtype_3D", 12.5),
            ("pid_200_luid_0x00000000_0x00012A3B_phys_0_eng_0_engtype_3D", 45.0),
            ("pid_200_luid_0x00000000_0x00012A3B_phys_0_eng_1_engtype_Compute", 82.4),
            ("pid_999_luid_0x00000000_0x000000FF_phys_0_eng_0_engtype_3D", 99.0),
        ]
        snap = parse_windows_pdh_gpu_snapshot(luid, 16 * GIB, 16 * GIB, ded_items, shared_items, engine_items)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(snap.vram_total, 16 * GIB)
        self.assertEqual(snap.vram_used, 9 * GIB)
        self.assertEqual(snap.gtt_total, 16 * GIB)
        self.assertEqual(snap.gtt_used, 768 * MIB)
        self.assertEqual(snap.gpu_util_pct, 82.4)

        # Unified Windows iGPU combines dedicated + shared into vram_used
        uni_snap = parse_windows_pdh_gpu_snapshot(
            luid, 16 * GIB, 16 * GIB, [("luid_0x0_0x12a3b_phys_0", 0.0)], shared_items, [], unified=True
        )
        assert uni_snap is not None
        self.assertEqual(uni_snap.vram_used, 768 * MIB)
        self.assertIsNone(uni_snap.gtt_used)

        # Empty PDH returns None rather than fabricating 0
        self.assertIsNone(parse_windows_pdh_gpu_snapshot(luid, 16 * GIB, 16 * GIB, [], [], []))

        # Process memory aggregation by PID filtered by LUID
        proc_items = [
            ("pid_4200_luid_0x00000000_0x00012A3B_phys_0", float(8 * GIB)),
            ("pid_4200_luid_0x00000000_0x00012A3B_phys_1", float(512 * MIB)),
            ("pid_8100_luid_0x00000000_0x00012A3B_phys_0", float(1 * GIB)),
            ("pid_9999_luid_0x00000000_0x000000FF_phys_0", float(4 * GIB)),
        ]
        names = {4200: "ollama.exe", 8100: "chrome.exe", 9999: "other.exe"}
        procs = parse_windows_pdh_gpu_processes(proc_items, luid_tag=luid, name_resolver=lambda p: names[p], limit=5)
        self.assertEqual(len(procs), 2)
        self.assertEqual(procs[0].pid, 4200)
        self.assertEqual(procs[0].name, "ollama.exe")
        self.assertEqual(procs[0].vram_bytes, 8 * GIB + 512 * MIB)
        self.assertEqual(procs[1].name, "chrome.exe")

        # Discrete GPU always ranks ahead of unified shared-only iGPU even if shared pool is larger
        igpu = GpuDevice(
            id="intel:0", vendor="intel", name="Intel Iris Xe", vram_total=16 * GIB, windows_luid="luid_0x0_0x1", windows_unified=True
        )
        dgpu = GpuDevice(
            id="amd:0", vendor="amd", name="AMD Radeon RX 6600", vram_total=8 * GIB, windows_luid="luid_0x0_0x2", windows_unified=False
        )
        with (
            mock.patch("vramfit.hardware._discover_nvidia_gpus", return_value=[]),
            mock.patch("vramfit.hardware._discover_amd_gpus", return_value=[]),
            mock.patch("vramfit.hardware._discover_windows_dxgi_gpus", return_value=[igpu, dgpu]),
            mock.patch("vramfit.hardware._discover_apple_gpus", return_value=[]),
        ):
            ordered = discover_gpus()
            self.assertEqual(ordered[0].id, "amd:0")
            self.assertEqual(ordered[1].id, "intel:0")


class TestHudCommonAndAggregation(unittest.TestCase):
    def test_clamp_position_prevents_offscreen_window(self) -> None:
        # Laptop unplugged from external monitor (saved x=2800, now 1920x1080)
        x, y = clamp_position(2800, 1200, 330, 240, 0, 0, 1920, 1080)
        self.assertLessEqual(x + 330, 1920)
        self.assertLessEqual(y + 240, 1080)
        self.assertGreaterEqual(x, 8)
        self.assertGreaterEqual(y, 8)

        # Negative saved coordinates clamped back inside workarea
        x2, y2 = clamp_position(-400, -100, 330, 240, 0, 28, 1920, 1052)
        self.assertEqual(x2, 8)
        self.assertEqual(y2, 36)

    def test_aggregate_step_runs_median_and_peaks(self) -> None:
        r1 = BenchResult(
            context=8192,
            kv_cache="ollama",
            target_prompt_tokens=6144,
            idle_vram_bytes=1 * GIB,
            peak_vram_bytes=11 * GIB,
            vram_total_bytes=20 * GIB,
            gtt_delta_bytes=10 * MIB,
            prefill_tps=1100.0,
            gen_tps=52.0,
            peak_temp_c=60.0,
            peak_power_w=210.0,
            status="OK",
        )
        r2 = BenchResult(
            context=8192,
            kv_cache="ollama",
            target_prompt_tokens=6144,
            idle_vram_bytes=1 * GIB,
            peak_vram_bytes=12 * GIB,
            vram_total_bytes=20 * GIB,
            gtt_delta_bytes=25 * MIB,
            prefill_tps=1500.0,
            gen_tps=58.0,
            peak_temp_c=65.0,
            peak_power_w=230.0,
            status="OK",
        )
        r3 = BenchResult(
            context=8192,
            kv_cache="ollama",
            target_prompt_tokens=6144,
            idle_vram_bytes=1 * GIB,
            peak_vram_bytes=11 * GIB,
            vram_total_bytes=20 * GIB,
            gtt_delta_bytes=15 * MIB,
            prefill_tps=1300.0,
            gen_tps=55.0,
            peak_temp_c=62.0,
            peak_power_w=220.0,
            status="OK",
        )
        agg = aggregate_step_runs([r1, r2, r3])
        self.assertEqual(agg.runs, 3)
        self.assertEqual(agg.prefill_tps, 1300.0)
        self.assertEqual(agg.gen_tps, 55.0)
        self.assertEqual(agg.peak_vram_bytes, 12 * GIB)
        self.assertEqual(agg.vram_delta_bytes, 11 * GIB)
        self.assertEqual(agg.gtt_delta_bytes, 25 * MIB)
        self.assertEqual(agg.peak_temp_c, 65.0)
        self.assertEqual(agg.peak_power_w, 230.0)

    def test_reports_dir_and_helpers(self) -> None:
        rdir = default_reports_dir()
        self.assertTrue(rdir.is_dir())
        with tempfile.TemporaryDirectory() as tmp:
            cmd, out_path = build_bench_cmd("http://127.0.0.1:11434", "qwen3:14b", "Find Max", "amd:card1", Path(tmp))
            self.assertIn("--jsonl-events", cmd)
            self.assertIn("--find-max", cmd)
            self.assertEqual(out_path.parent, Path(tmp))
        self.assertEqual(len(render_sparkline([0.0, 50.0, 100.0])), 3)
        tbl = format_mini_table([{"context": 4096, "peak_vram_bytes": 11 * GIB, "prefill_tps": 1500.0, "gen_tps": 60.0, "status": "OK"}])
        self.assertIn("4096", tbl)

    def test_cli_rejects_invalid_bounds(self) -> None:
        bench = str(REPO_ROOT / "bench.py")
        for bad_args in (["--runs", "0"], ["--runs", "25"], ["--fill-ratio", "0.99"], ["--gpu", "does-not-exist-999"]):
            proc = subprocess.run(
                [sys.executable, bench, *bad_args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(proc.returncode, 2, f"Expected exit 2 for {bad_args}, got {proc.returncode}")

    def test_local_url_and_free_port(self) -> None:
        self.assertTrue(is_local_url("http://127.0.0.1:11434"))
        self.assertTrue(is_local_url("http://localhost:8080"))
        self.assertTrue(is_local_url("http://[::1]:11434"))
        self.assertFalse(is_local_url("http://192.168.1.50:11434"))
        self.assertFalse(is_local_url("https://api.example.com/v1"))
        port = pick_free_port()
        self.assertGreater(port, 1024)
        self.assertLess(port, 65536)

    def test_build_bench_env_resolves_from_unrelated_cwd(self) -> None:
        # Regression test: launching `-m vramfit.cli` from /tmp must work without pip install
        proc = subprocess.run(
            [sys.executable, "-m", "vramfit.cli", "--version"],
            cwd=tempfile.gettempdir(),
            env=build_bench_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("vramfit", proc.stdout)

    def test_hud_controller_url_normalization_and_snapshot(self) -> None:
        ctrl = HudController(endpoint_url="http://127.0.0.1:11434", start_threads=False)
        self.assertEqual(ctrl.set_endpoint_url("127.0.0.1:8080/"), "http://127.0.0.1:8080")
        snap = ctrl.snapshot()
        self.assertEqual(snap.run_state, "idle")
        ctrl.shutdown()

    def test_vram_process_parsers_and_ollama_merge(self) -> None:
        fdinfo = "pos:\t0\ndrm-driver:\tamdgpu\ndrm-client-id:\t42\ndrm-memory-vram:\t512000 KiB\n"
        cid, vram_b = parse_drm_fdinfo_vram(fdinfo)
        self.assertEqual(cid, "42")
        self.assertEqual(vram_b, 512000 * 1024)

        nv_out = "1234, /usr/bin/python3, 4096\n5678, C:\\Program Files\\llama\\server.exe, 2048\n1234, /usr/bin/python3, 512\n"
        nv_procs = parse_nvidia_compute_apps(nv_out)
        self.assertEqual(len(nv_procs), 2)
        self.assertEqual(nv_procs[0].pid, 1234)
        self.assertEqual(nv_procs[0].name, "python3")
        self.assertEqual(nv_procs[0].vram_bytes, 4608 * MIB)
        self.assertEqual(nv_procs[1].name, "server.exe")

        # Dockerized Ollama missing from /proc gets merged cleanly
        base = [VramProcess(pid=100, name="gnome-shell", vram_bytes=400 * MIB)]
        merged = merge_ollama_vram_processes(base, [{"name": "qwen3:14b", "size_vram_bytes": 11 * GIB}], limit=5)
        self.assertEqual(merged[0].source, "ollama")
        self.assertIn("qwen3:14b", merged[0].name)

    def test_alert_evaluator_spillover_vram_and_thermal(self) -> None:
        ev = AlertEvaluator(notify_cooldown_sec=60.0)
        # Idle baseline
        st0, n0 = ev.evaluate(GpuSnapshot(vram_total=20 * GIB, vram_used=2 * GIB, gtt_used=200 * MIB, temp_c=40.0), now=10.0)
        self.assertEqual(st0.level, "ok")
        self.assertFalse(n0)

        # VRAM 91% -> warn + notify
        st1, n1 = ev.evaluate(GpuSnapshot(vram_total=20 * GIB, vram_used=int(18.2 * GIB), gtt_used=220 * MIB, temp_c=65.0), now=20.0)
        self.assertEqual(st1.level, "warn")
        self.assertTrue(n1)

        # Sudden AMD GTT spillover spike -> crit + immediate escalation notify
        st2, n2 = ev.evaluate(GpuSnapshot(vram_total=20 * GIB, vram_used=17 * GIB, gtt_used=int(1.2 * GIB), temp_c=70.0), now=25.0)
        self.assertEqual(st2.level, "crit")
        self.assertEqual(st2.badge, "SPILLOVER")
        self.assertTrue(n2)

        # Repeated tick within cooldown does not spam notify
        st3, n3 = ev.evaluate(GpuSnapshot(vram_total=20 * GIB, vram_used=17 * GIB, gtt_used=int(1.2 * GIB), temp_c=70.0), now=30.0)
        self.assertEqual(st3.level, "crit")
        self.assertFalse(n3)

    def test_idle_unload_tracker_and_recommended_command(self) -> None:
        tr = IdleUnloadTracker(enabled=True, timeout_sec=120, util_threshold_pct=5.0)
        # Active GPU resets timer
        fire, rem = tr.update(now=100.0, has_loaded_models=True, gpu_util_pct=42.0)
        self.assertFalse(fire)
        self.assertIsNone(rem)

        # Idle starts counting down
        fire1, rem1 = tr.update(now=110.0, has_loaded_models=True, gpu_util_pct=1.0)
        self.assertFalse(fire1)
        self.assertEqual(rem1, 120)

        fire2, rem2 = tr.update(now=170.0, has_loaded_models=True, gpu_util_pct=2.0)
        self.assertFalse(fire2)
        self.assertEqual(rem2, 60)

        # Reaches 120s -> triggers unload once
        fire3, rem3 = tr.update(now=231.0, has_loaded_models=True, gpu_util_pct=0.0)
        self.assertTrue(fire3)
        self.assertEqual(rem3, 0)

        # Optimal command generation for Ollama & GGUF (POSIX)
        ol_cmd = build_recommended_command(
            {"mode": "external", "model": "qwen3:14b", "sweet_spot": {"context": 16384}},
            os_name="Linux",
        )
        self.assertEqual(ol_cmd, "OLLAMA_CONTEXT_LENGTH=16384 ollama run qwen3:14b")
        gguf_cmd = build_recommended_command(
            {"mode": "managed", "model": "gemma-4-12b.gguf", "sweet_spot": {"context": 32768, "kv_k": "q8_0", "kv_v": "q8_0"}},
            os_name="Linux",
        )
        assert gguf_cmd is not None
        self.assertIn("llama-server", gguf_cmd)
        self.assertIn("-c 32768", gguf_cmd)
        self.assertIn("-ctk q8_0", gguf_cmd)

    def test_pure_python_rgba_renderers(self) -> None:
        bar_dark = render_vram_bar_rgba(300, 10, 65.0, llm_pct=55.0, theme="dark")
        bar_light = render_vram_bar_rgba(300, 10, 65.0, llm_pct=55.0, theme="light")
        self.assertEqual(len(bar_dark), 300 * 10 * 4)
        self.assertEqual(len(bar_light), 300 * 10 * 4)
        self.assertNotEqual(bar_dark[:4], bar_light[:4])
        # Middle row: x=75 (25%) is inside Ollama blue segment, x=180 (60%) is inside Other red segment
        mid_y = 5
        px_llm = bar_dark[(mid_y * 300 + 75) * 4 : (mid_y * 300 + 75) * 4 + 3]
        px_other = bar_dark[(mid_y * 300 + 180) * 4 : (mid_y * 300 + 180) * 4 + 3]
        self.assertGreater(px_llm[2], px_llm[0])     # Blue dominant in Ollama segment
        self.assertGreater(px_other[0], px_other[2]) # Red dominant in Other Apps segment
        spark = render_sparkline_rgba(300, 28, [12.0, 25.0, 57.3, 62.0], alert_level="ok", theme="dark")
        self.assertEqual(len(spark), 300 * 28 * 4)
        spark_light = render_sparkline_rgba(300, 28, [85.0, 94.0], alert_level="crit", theme="light")
        self.assertEqual(len(spark_light), 300 * 28 * 4)

        ppm = rgba_to_ppm(bar_dark, 300, 10)
        self.assertTrue(ppm.startswith(b"P6\n300 10\n255\n"))
        self.assertEqual(len(ppm), len(b"P6\n300 10\n255\n") + 300 * 10 * 3)
        try:
            import tkinter as tk

            root = tk.Tk()
            root.withdraw()
            try:
                img = tk.PhotoImage(master=root, format="ppm", data=ppm)
                self.assertEqual(img.width(), 300)
                self.assertEqual(img.height(), 10)
            finally:
                root.destroy()
        except (ImportError, Exception) as exc:
            # Skip live Tk PhotoImage verification on headless/no-tk environments
            if not isinstance(exc, ImportError) and "display" not in str(exc).lower():
                raise

    def test_hud_tk_contains_only_bmp_characters(self) -> None:
        # Tcl/Tk 8.6 on Windows & macOS raises TclError for any Unicode char > U+FFFF
        tk_src = (REPO_ROOT / "vramfit" / "hud_tk.py").read_text(encoding="utf-8")
        non_bmp = [f"U+{ord(ch):04X}" for ch in tk_src if ord(ch) > 0xFFFF]
        self.assertEqual(non_bmp, [], f"Non-BMP characters break Tcl/Tk 8.6 on Windows/macOS: {non_bmp}")

    def test_windows_command_formatting_and_frozen_cli_resolution(self) -> None:
        win_ol = build_recommended_command(
            {"mode": "external", "model": "qwen3:14b", "sweet_spot": {"context": 16384}},
            os_name="Windows",
        )
        self.assertEqual(win_ol, "$env:OLLAMA_CONTEXT_LENGTH=16384; ollama run qwen3:14b")

        win_gguf = build_recommended_command(
            {
                "mode": "managed",
                "model": r"C:\My Models\gemma 4.gguf",
                "sweet_spot": {"context": 32768, "kv_k": "q8_0", "kv_v": "q8_0"},
            },
            os_name="Windows",
        )
        assert win_gguf is not None
        self.assertIn(r'-m "C:\My Models\gemma 4.gguf"', win_gguf)

        env = build_bench_env()
        self.assertEqual(env.get("PYTHONUTF8"), "1")
        self.assertEqual(env.get("PYTHONIOENCODING"), "utf-8:replace")

        with tempfile.TemporaryDirectory() as tmp:
            fake_hud = Path(tmp) / "vramfit-hud.exe"
            fake_hud.write_bytes(b"")
            with (
                mock.patch.object(sys, "frozen", True, create=True),
                mock.patch.object(sys, "executable", str(fake_hud)),
                mock.patch("vramfit.hud_common.platform.system", return_value="Windows"),
                mock.patch("vramfit.hud_common.shutil.which", return_value=None),
            ):
                with self.assertRaises(FileNotFoundError):
                    resolve_cli_invocation()

                sibling_cli = Path(tmp) / "vramfit.exe"
                sibling_cli.write_bytes(b"")
                self.assertEqual(resolve_cli_invocation(), [str(sibling_cli.resolve())])

            # Non-frozen Windows pythonw.exe prefers sibling python.exe for clean stdout pipes
            fake_pyw = Path(tmp) / "pythonw.exe"
            fake_py = Path(tmp) / "python.exe"
            fake_pyw.write_bytes(b"")
            fake_py.write_bytes(b"")
            with (
                mock.patch.object(sys, "frozen", False, create=True),
                mock.patch.object(sys, "executable", str(fake_pyw)),
                mock.patch("vramfit.hud_common.platform.system", return_value="Windows"),
            ):
                self.assertEqual(resolve_cli_invocation(), [str(fake_py), "-u", "-m", "vramfit.cli"])

    def test_cli_survives_legacy_windows_codepage_pipe(self) -> None:
        # Simulate piped Turkish/Western Windows codepages (cp1254 / cp1252) without PYTHONUTF8
        bench = str(REPO_ROOT / "bench.py")
        ex1 = str(REPO_ROOT / "examples" / "qwen3_14b_7900xt.json")
        ex2 = str(REPO_ROOT / "examples" / "qwen3_14b_7900xt_highctx.json")
        for cp in ("cp1254", "cp1252"):
            env = os.environ.copy()
            env["PYTHONIOENCODING"] = cp
            env.pop("PYTHONUTF8", None)
            proc = subprocess.run(
                [sys.executable, bench, "--compare", ex1, ex2],
                env=env,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
            proc_probe = subprocess.run(
                [sys.executable, bench, "--probe"],
                env=env,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_probe.returncode, 0, proc_probe.stderr.decode("utf-8", errors="replace"))


if __name__ == "__main__":
    unittest.main()
