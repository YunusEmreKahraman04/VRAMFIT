#!/usr/bin/env python3
"""Zero-dependency unittest suite for vramfit (bench.py)."""

from __future__ import annotations

import http.server
import json
import platform
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
BENCH = str(REPO_ROOT / "bench.py")


class _ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _start_server(handler_cls: type[http.server.BaseHTTPRequestHandler]) -> tuple[_ThreadedServer, int]:
    srv = _ThreadedServer(("127.0.0.1", 0), handler_cls)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port


class TestVramfitCLI(unittest.TestCase):
    def test_external_openai_sse_and_oom_skip(self) -> None:
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                if self.path == "/v1/models":
                    self._json(200, {"data": [{"id": "mock-openai-14b"}]})
                else:
                    self._json(404, {"error": "not found"})

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode())
                if self.path == "/tokenize":
                    self._json(200, {"tokens": list(range(max(1, len(body.get("content", "")) // 4)))})
                    return
                if self.path == "/v1/chat/completions":
                    pt = max(1, len(body["messages"][0]["content"]) // 4)
                    mt = int(body.get("max_tokens", 16))
                    if pt > 14000:
                        self._json(500, {"error": "failed to allocate KV buffer: out of memory"})
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    time.sleep(0.02)
                    for _ in range(mt):
                        chunk = {"choices": [{"delta": {"content": "tok "}}]}
                        self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                    final = {
                        "choices": [{"delta": {}, "finish_reason": "length"}],
                        "usage": {"prompt_tokens": pt, "completion_tokens": mt},
                        "timings": {
                            "prompt_n": pt,
                            "prompt_per_second": 1200.0,
                            "predicted_n": mt,
                            "predicted_per_second": 60.0,
                        },
                    }
                    self.wfile.write(f"data: {json.dumps(final)}\n\ndata: [DONE]\n\n".encode())

            def _json(self, code: int, obj: Any) -> None:
                raw = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv, port = _start_server(Handler)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                jpath = Path(tmp) / "out.json"
                proc = subprocess.run(
                    [
                        sys.executable,
                        BENCH,
                        "--url",
                        f"http://127.0.0.1:{port}",
                        "--ctx",
                        "4096,8192,16384,32768,65536",
                        "--max-tokens",
                        "16",
                        "--json",
                        str(jpath),
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                data = json.loads(jpath.read_text(encoding="utf-8"))
                statuses = {r["context"]: r["status"] for r in data["results"]}
                self.assertEqual(statuses[4096], "OK")
                self.assertEqual(statuses[16384], "OK")
                self.assertEqual(statuses[32768], "OOM")
                self.assertEqual(statuses[65536], "SKIPPED")
                self.assertEqual(data["sweet_spot"]["context"], 16384)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_ollama_capped_cpu_split_and_truncated(self) -> None:
        state = {"mode": "capped", "last_ctx": 4096}

        class OllamaHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                if self.path == "/api/version":
                    self._json(200, {"version": "0.40.17"})
                elif self.path == "/api/ps":
                    if state["mode"] == "capped":
                        ctx_len = min(state["last_ctx"], 8192)
                        vram = 10_000_000_000
                        size = 10_000_000_000
                    elif state["mode"] == "cpu_split":
                        ctx_len = state["last_ctx"]
                        vram = 7_000_000_000
                        size = 10_000_000_000
                    else:
                        ctx_len = state["last_ctx"]
                        vram = 10_000_000_000
                        size = 10_000_000_000
                    self._json(
                        200,
                        {
                            "models": [
                                {
                                    "name": "qwen3:14b",
                                    "size": size,
                                    "size_vram": vram,
                                    "context_length": ctx_len,
                                }
                            ]
                        },
                    )
                else:
                    self._json(404, {})

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode())
                ctx = int(body["options"]["num_ctx"])
                state["last_ctx"] = ctx
                pt = max(1, len(body["messages"][0]["content"]) // 4)
                if state["mode"] == "truncated" and ctx >= 8192:
                    pt = 1024  # simulate silent truncation
                mt = int(body["options"]["num_predict"])
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.end_headers()
                self.wfile.write((json.dumps({"message": {"content": "ok"}, "done": False}) + "\n").encode())
                self.wfile.write(
                    (
                        json.dumps(
                            {
                                "done": True,
                                "prompt_eval_count": pt,
                                "prompt_eval_duration": int(pt / 1000 * 1e9),
                                "eval_count": mt,
                                "eval_duration": int(mt / 50.0 * 1e9),
                            }
                        )
                        + "\n"
                    ).encode()
                )

            def _json(self, code: int, obj: Any) -> None:
                raw = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv, port = _start_server(OllamaHandler)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                # 1) CAPPED when Ollama reports context_length=8192 for ctx=16384
                state["mode"] = "capped"
                j1 = Path(tmp) / "capped.json"
                r1 = subprocess.run(
                    [
                        sys.executable,
                        BENCH,
                        "--url",
                        f"http://127.0.0.1:{port}",
                        "--model-name",
                        "qwen3:14b",
                        "--ctx",
                        "4096,8192,16384",
                        "--max-tokens",
                        "16",
                        "--no-warmup",
                        "--json",
                        str(j1),
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                )
                self.assertEqual(r1.returncode, 0, r1.stderr)
                s1 = {r["context"]: r["status"] for r in json.loads(j1.read_text(encoding="utf-8"))["results"]}
                self.assertEqual(s1[8192], "OK")
                self.assertEqual(s1[16384], "CAPPED")

                # 2) CPU_SPLIT when size_vram is 70% of size
                state["mode"] = "cpu_split"
                j2 = Path(tmp) / "split.json"
                r2 = subprocess.run(
                    [
                        sys.executable,
                        BENCH,
                        "--url",
                        f"http://127.0.0.1:{port}",
                        "--model-name",
                        "qwen3:14b",
                        "--ctx",
                        "4096,8192",
                        "--max-tokens",
                        "16",
                        "--no-warmup",
                        "--json",
                        str(j2),
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                )
                self.assertEqual(r2.returncode, 0, r2.stderr)
                s2 = {r["context"]: r["status"] for r in json.loads(j2.read_text(encoding="utf-8"))["results"]}
                self.assertEqual(s2[4096], "CPU_SPLIT")
                self.assertEqual(s2[8192], "SKIPPED")

                # 3) TRUNCATED when prompt tokens silently shrink
                state["mode"] = "truncated"
                j3 = Path(tmp) / "trunc.json"
                r3 = subprocess.run(
                    [
                        sys.executable,
                        BENCH,
                        "--url",
                        f"http://127.0.0.1:{port}",
                        "--model-name",
                        "qwen3:14b",
                        "--ctx",
                        "4096,8192,16384",
                        "--max-tokens",
                        "16",
                        "--no-warmup",
                        "--json",
                        str(j3),
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                )
                self.assertEqual(r3.returncode, 0, r3.stderr)
                s3 = {r["context"]: r["status"] for r in json.loads(j3.read_text(encoding="utf-8"))["results"]}
                self.assertEqual(s3[4096], "OK")
                self.assertEqual(s3[8192], "TRUNCATED")
                self.assertEqual(s3[16384], "SKIPPED")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_find_max_and_jsonl_events(self) -> None:
        state = {"last_ctx": 2048}

        class CapHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                if self.path == "/api/version":
                    self._json(200, {"version": "0.40.17"})
                elif self.path == "/api/ps":
                    self._json(
                        200,
                        {
                            "models": [
                                {
                                    "name": "qwen3:14b",
                                    "size": 1000,
                                    "size_vram": 1000,
                                    "context_length": min(state["last_ctx"], 9216),
                                }
                            ]
                        },
                    )
                else:
                    self._json(404, {})

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode())
                ctx = int(body["options"]["num_ctx"])
                state["last_ctx"] = ctx
                pt = max(1, len(body["messages"][0]["content"]) // 4)
                mt = int(body["options"]["num_predict"])
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.end_headers()
                self.wfile.write((json.dumps({"message": {"content": "ok"}, "done": False}) + "\n").encode())
                self.wfile.write(
                    (
                        json.dumps(
                            {
                                "done": True,
                                "prompt_eval_count": pt,
                                "prompt_eval_duration": int(pt / 1000 * 1e9),
                                "eval_count": mt,
                                "eval_duration": int(mt / 50.0 * 1e9),
                            }
                        )
                        + "\n"
                    ).encode()
                )

            def _json(self, code: int, obj: Any) -> None:
                raw = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv, port = _start_server(CapHandler)
        try:
            proc = subprocess.run(
                [
                    sys.executable,
                    BENCH,
                    "--url",
                    f"http://127.0.0.1:{port}",
                    "--model-name",
                    "qwen3:14b",
                    "--find-max",
                    "--min-ctx",
                    "2048",
                    "--max-ctx",
                    "16384",
                    "--ctx-step",
                    "1024",
                    "--max-tokens",
                    "16",
                    "--jsonl-events",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
            self.assertGreater(len(lines), 2)
            events = [json.loads(ln) for ln in lines]  # every stdout line MUST be valid JSON
            event_types = [e["event"] for e in events]
            self.assertIn("step_start", event_types)
            self.assertIn("step_done", event_types)
            self.assertEqual(event_types[-1], "summary")
            summary = events[-1]
            self.assertEqual(summary["max_safe"]["context"], 9216)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_managed_mode_kv_tier_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            fake_model = tmpdir / "fake-model-q4.gguf"
            fake_model.write_bytes(b"GGUF-FAKE")
            fake_bin = tmpdir / "fake_llama_server.py"
            fake_bin.write_text(
                f"""#!{sys.executable}
import http.server, json, socketserver, sys

if "--help" in sys.argv:
    print("  -fa, --flash-attn [on|off|auto]")
    sys.exit(0)

def arg_val(flag, default=None):
    if flag in sys.argv:
        i = sys.argv.index(flag)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return default

port = int(arg_val("--port", "18995"))
ctx = int(arg_val("-c", "4096"))
ctk = arg_val("-ctk", "f16")

if ctk == "f16" and ctx >= 16384:
    print("ggml_backend_sched_alloc_splits: failed to allocate VRAM: out of memory", flush=True)
    sys.exit(1)

class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): return
    def do_GET(self):
        if self.path == "/health":
            b = json.dumps({{"status": "ok"}}).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode())
        if self.path == "/tokenize":
            b = json.dumps({{"tokens": list(range(max(1, len(body.get("content", "")) // 4)))}}).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
            return
        pt = max(1, len(body["messages"][0]["content"]) // 4)
        mt = int(body.get("max_tokens", 16))
        self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
        for _ in range(mt):
            self.wfile.write(f"data: {{json.dumps({{'choices': [{{'delta': {{'content': 'x '}}}}]}})}}\\n\\n".encode())
        final = {{
            "choices": [{{"delta": {{}}, "finish_reason": "length"}}],
            "usage": {{"prompt_tokens": pt, "completion_tokens": mt}},
            "timings": {{"prompt_n": pt, "prompt_per_second": 1200.0, "predicted_n": mt, "predicted_per_second": 58.0}},
        }}
        self.wfile.write(f"data: {{json.dumps(final)}}\\n\\ndata: [DONE]\\n\\n".encode())

socketserver.TCPServer.allow_reuse_address = True
with socketserver.TCPServer(("127.0.0.1", port), H) as srv:
    srv.serve_forever()
""",
                encoding="utf-8",
            )
            fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IEXEC)
            if platform.system() == "Windows":
                wrapper = tmpdir / "fake_llama_server.cmd"
                wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{fake_bin}" %*\r\n', encoding="utf-8")
                llama_arg = str(wrapper)
            else:
                llama_arg = str(fake_bin)
            jpath = tmpdir / "managed.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    BENCH,
                    "--model",
                    str(fake_model),
                    "--llama-server",
                    llama_arg,
                    "--port",
                    "18995",
                    "--ctx",
                    "4096,8192,16384,32768",
                    "--kv",
                    "f16,q8_0",
                    "--max-tokens",
                    "16",
                    "--json",
                    str(jpath),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(jpath.read_text(encoding="utf-8"))
            by_pair = {(r["kv_cache"], r["context"]): r["status"] for r in data["results"]}
            self.assertEqual(by_pair[("f16/f16", 8192)], "OK")
            self.assertEqual(by_pair[("f16/f16", 16384)], "OOM")
            self.assertEqual(by_pair[("f16/f16", 32768)], "SKIPPED")
            self.assertEqual(by_pair[("q8_0/q8_0", 32768)], "OK")
            self.assertIn("-ctk q8_0 -ctv q8_0", proc.stdout)

    def test_compare_markdown_summary_on_examples(self) -> None:
        ex1 = REPO_ROOT / "examples" / "qwen3_14b_7900xt.json"
        ex2 = REPO_ROOT / "examples" / "qwen3_14b_7900xt_highctx.json"
        r_cmp = subprocess.run(
            [sys.executable, BENCH, "--compare", str(ex1), str(ex2)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.assertEqual(r_cmp.returncode, 0, r_cmp.stderr)
        self.assertIn("32768", r_cmp.stdout)

        r_md = subprocess.run(
            [sys.executable, BENCH, "--markdown-from", str(ex1)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.assertEqual(r_md.returncode, 0, r_md.stderr)
        self.assertIn("`qwen3:14b`", r_md.stdout)
        self.assertIn("YunusEmreKahraman04/VRAMFIT", r_md.stdout)

        r_sum = subprocess.run(
            [sys.executable, BENCH, "--summary", str(REPO_ROOT / "examples")],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.assertEqual(r_sum.returncode, 0, r_sum.stderr)
        self.assertIn("qwen3_14b_7900xt.json", r_sum.stdout)


if __name__ == "__main__":
    unittest.main()
