"""LLM HTTP backends (OpenAI SSE, Ollama native /api/chat + /api/ps) and llama-server manager."""

from __future__ import annotations

import collections
import http.client
import json
import logging
import platform
import re
import socket
import subprocess
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from typing import Any

from . import MIB
from .hardware import GpuDevice, subprocess_no_window_kwargs

logger = logging.getLogger(__name__)

_CORPUS_PARAGRAPHS = [
    (
        "Modern transformer inference splits work into two distinct phases: prompt evaluation "
        "(prefill), which is largely compute-bound due to batched matrix multiplications across "
        "all input tokens, and autoregressive decoding (generation), which is typically "
        "memory-bandwidth-bound because each step reads model weights and the growing KV-cache."
    ),
    (
        "When the context window expands from four thousand to thirty-two thousand tokens, "
        "KV-cache memory scales linearly with sequence length, layer count, and key-value heads, "
        "while attention scratchpad buffers can spike sharply during prefill unless Flash Attention "
        "is enabled in the runtime backend."
    ),
    (
        "Quantizing key and value caches from FP16 down to Q8_0 or Q4_0 cuts cache footprint "
        "roughly in half or to a quarter, allowing larger contexts to remain strictly inside "
        "dedicated GPU VRAM instead of silently spilling across the PCIe bus into host memory."
    ),
    (
        "On Linux AMD systems using amdgpu, memory pressure beyond dedicated VRAM first appears "
        "as a rapid climb in GTT allocation, accompanied by a sharp cliff in token generation "
        "throughput long before the process triggers a hard out-of-memory failure."
    ),
    (
        "Practical local benchmarking must also defeat server-side prefix caching by injecting "
        "a unique non-repeating header at the start of every measurement prompt, guaranteeing "
        "that reported prefill rates reflect full prompt processing rather than cached reuse."
    ),
    (
        "Balanced systems engineering evaluates not only peak capacity, but also sustained "
        "responsiveness: time to first token governs interactive feel for long documents, "
        "whereas steady decode speed determines usability for streaming code and summaries."
    ),
]

_OOM_PATTERNS = (
    "out of memory",
    "failed to allocate",
    "cuda error: out of memory",
    "hiperroroutofmemory",
    "vk_error_out_of_device_memory",
    "not enough memory",
    "ggml_backend_sched_alloc_splits",
    "unable to allocate",
    "bad_alloc",
    "exceeds the available context",
)


def looks_like_oom(text: str) -> bool:
    low = text.lower()
    return any(pat in low for pat in _OOM_PATTERNS)


def is_local_url(url: str) -> bool:
    """Return True if URL targets localhost / loopback (safe to pair with local GPU VRAM)."""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").strip().lower()
    return host in ("", "localhost", "127.0.0.1", "::1", "0.0.0.0")


def pick_free_port(host: str = "127.0.0.1") -> int:
    """Bind an ephemeral TCP port and return an available port number."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def _open_http_connection(url: str, timeout: float) -> tuple[http.client.HTTPConnection, str]:
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or "127.0.0.1"
    is_https = parsed.scheme == "https"
    port = parsed.port or (443 if is_https else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    conn: http.client.HTTPConnection = (
        http.client.HTTPSConnection(host, port, timeout=timeout)
        if is_https
        else http.client.HTTPConnection(host, port, timeout=timeout)
    )
    return conn, path


def http_json_get(url: str, timeout: float = 5.0) -> tuple[int, Any]:
    conn, path = _open_http_connection(url, timeout)
    try:
        conn.request("GET", path, headers={"Accept": "application/json"})
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            data = raw
        return resp.status, data
    finally:
        conn.close()


def http_json_post(url: str, payload: dict[str, Any], timeout: float = 15.0) -> tuple[int, Any]:
    conn, path = _open_http_connection(url, timeout)
    body_bytes = json.dumps(payload).encode("utf-8")
    try:
        conn.request(
            "POST",
            path,
            body=body_bytes,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            data = raw
        return resp.status, data
    finally:
        conn.close()


def _build_text_for_char_len(target_chars: int, run_tag: str) -> str:
    header = (
        f"[vramfit-nonce:{run_tag}] Below are technical telemetry notes. "
        "Read them carefully; you will summarize the main themes at the end.\n\n"
    )
    footer = (
        "\n\nTask: Write a thorough, continuous technical summary of the notes above in plain "
        "prose without bullet points or short answers. Continue writing in detail until stopped."
    )
    budget = max(120, target_chars - len(header) - len(footer))
    chunks: list[str] = []
    acc = 0
    idx = 0
    while acc < budget:
        para = f"(Section {idx + 1}, ref {run_tag[:6]}-{idx:04d}) {_CORPUS_PARAGRAPHS[idx % len(_CORPUS_PARAGRAPHS)]}\n\n"
        chunks.append(para)
        acc += len(para)
        idx += 1
    body = "".join(chunks)[:budget]
    return header + body + footer


class TokenCalibrator:
    """Calibrates synthetic prompt length via /tokenize or observed usage.prompt_tokens."""

    def __init__(self, base_url: str, timeout: float = 15.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.chars_per_token: float = 4.0
        self._tokenize_supported: bool | None = None

    def _try_tokenize(self, text: str) -> int | None:
        if self._tokenize_supported is False:
            return None
        try:
            status, body = http_json_post(f"{self.base_url}/tokenize", {"content": text}, timeout=self.timeout)
            if status == 200 and isinstance(body, dict) and isinstance(body.get("tokens"), list):
                self._tokenize_supported = True
                return len(body["tokens"])
            self._tokenize_supported = False
        except (OSError, http.client.HTTPException, TimeoutError, ValueError) as exc:
            logger.debug("/tokenize probe failed: %s", exc)
            self._tokenize_supported = False
        return None

    def calibrate_if_possible(self) -> None:
        sample = _build_text_for_char_len(2400, "calib000")
        tok = self._try_tokenize(sample)
        if tok and tok > 0:
            self.chars_per_token = len(sample) / tok

    def update_from_observation(self, text: str, actual_prompt_tokens: int | None) -> None:
        if actual_prompt_tokens and actual_prompt_tokens > 32:
            effective_tokens = max(16, actual_prompt_tokens - 24)
            observed = len(text) / effective_tokens
            if 1.5 <= observed <= 8.0:
                self.chars_per_token = 0.3 * self.chars_per_token + 0.7 * observed

    def build_prompt(self, target_tokens: int) -> str:
        run_tag = uuid.uuid4().hex[:12]
        content_tokens = max(64, target_tokens - 32)
        est_chars = int(content_tokens * self.chars_per_token)
        prompt = _build_text_for_char_len(est_chars, run_tag)
        if self._tokenize_supported is not False:
            tok_count = self._try_tokenize(prompt)
            if tok_count and tok_count > 0:
                self.chars_per_token = len(prompt) / tok_count
                err = abs(tok_count - content_tokens) / max(1, content_tokens)
                if err > 0.04:
                    prompt = _build_text_for_char_len(int(content_tokens * self.chars_per_token), run_tag)
        return prompt


def detect_endpoint_model_name(base_url: str, timeout: float = 10.0) -> str | None:
    try:
        status, data = http_json_get(f"{base_url.rstrip('/')}/v1/models", timeout=timeout)
        if status == 200 and isinstance(data, dict):
            models = data.get("data")
            if isinstance(models, list) and models:
                first = models[0]
                if isinstance(first, dict) and first.get("id"):
                    return str(first["id"])
    except (OSError, http.client.HTTPException, TimeoutError, ValueError) as exc:
        logger.debug("Model discovery failed at %s: %s", base_url, exc)
    return None


@dataclass
class CompletionMetrics:
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    prefill_tps: float | None = None
    gen_tps: float | None = None
    ttft_sec: float | None = None
    total_sec: float | None = None
    timing_source: str = ""
    http_status: int = 200
    error_message: str = ""


def run_chat_completion_stream(
    base_url: str,
    prompt: str,
    max_tokens: int,
    model_name: str,
    timeout: float,
    api_key: str | None = None,
    send_cache_prompt_false: bool = False,
) -> CompletionMetrics:
    url = f"{base_url.rstrip('/')}/v1/chat/completions"
    payload: dict[str, Any] = {
        "model": model_name,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0.0,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if send_cache_prompt_false:
        payload["cache_prompt"] = False

    headers = {"Content-Type": "application/json", "Accept": "text/event-stream, application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    metrics = CompletionMetrics()
    conn, path = _open_http_connection(url, timeout)
    t_start = time.perf_counter()
    t_first_token: float | None = None
    chunk_token_estimate = 0
    timings_obj: dict[str, Any] | None = None
    usage_obj: dict[str, Any] | None = None

    try:
        conn.request("POST", path, body=json.dumps(payload).encode("utf-8"), headers=headers)
        resp = conn.getresponse()
        metrics.http_status = resp.status
        content_type = (resp.getheader("Content-Type") or "").lower()

        if resp.status != 200:
            err_raw = resp.read(4096).decode("utf-8", errors="replace").strip()
            metrics.error_message = f"HTTP {resp.status}: {err_raw[:240]}"
            metrics.total_sec = time.perf_counter() - t_start
            return metrics

        if "text/event-stream" not in content_type and "application/json" in content_type:
            raw = resp.read().decode("utf-8", errors="replace")
            t_end = time.perf_counter()
            data = json.loads(raw)
            if isinstance(data, dict):
                usage_obj = data.get("usage")
                timings_obj = data.get("timings")
            metrics.total_sec = t_end - t_start
        else:
            while True:
                raw_line = resp.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    event = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                if isinstance(event.get("timings"), dict):
                    timings_obj = event["timings"]
                if isinstance(event.get("usage"), dict):
                    usage_obj = event["usage"]
                choices = event.get("choices")
                if isinstance(choices, list) and choices:
                    delta = choices[0].get("delta") or {}
                    text_piece = delta.get("content") or delta.get("reasoning_content") or ""
                    if text_piece:
                        if t_first_token is None:
                            t_first_token = time.perf_counter()
                        chunk_token_estimate += 1
            metrics.total_sec = time.perf_counter() - t_start
    except (socket.timeout, TimeoutError):
        metrics.http_status = 0
        metrics.error_message = f"TIMEOUT ({timeout:.0f}s)"
        metrics.total_sec = time.perf_counter() - t_start
        return metrics
    except (http.client.HTTPException, ConnectionError, OSError) as exc:
        metrics.http_status = 0
        metrics.error_message = f"CONNECTION_ERROR: {exc}"
        metrics.total_sec = time.perf_counter() - t_start
        return metrics
    finally:
        conn.close()

    if t_first_token is not None:
        metrics.ttft_sec = max(1e-6, t_first_token - t_start)

    if isinstance(usage_obj, dict):
        if usage_obj.get("prompt_tokens") is not None:
            metrics.prompt_tokens = int(usage_obj["prompt_tokens"])
        if usage_obj.get("completion_tokens") is not None:
            metrics.completion_tokens = int(usage_obj["completion_tokens"])

    if isinstance(timings_obj, dict):
        p_n = timings_obj.get("prompt_n")
        g_n = timings_obj.get("predicted_n")
        p_tps = timings_obj.get("prompt_per_second")
        g_tps = timings_obj.get("predicted_per_second")
        p_ms = timings_obj.get("prompt_ms")
        g_ms = timings_obj.get("predicted_ms")

        if p_n is not None and int(p_n) > 0:
            metrics.prompt_tokens = int(p_n)
        if g_n is not None and int(g_n) > 0:
            metrics.completion_tokens = int(g_n)
        if p_tps is not None and float(p_tps) > 0:
            metrics.prefill_tps = float(p_tps)
        elif p_n and p_ms and float(p_ms) > 0:
            metrics.prefill_tps = float(p_n) / (float(p_ms) / 1000.0)
        if g_tps is not None and float(g_tps) > 0:
            metrics.gen_tps = float(g_tps)
        elif g_n and g_ms and float(g_ms) > 0:
            metrics.gen_tps = float(g_n) / (float(g_ms) / 1000.0)
        if metrics.prefill_tps is not None or metrics.gen_tps is not None:
            metrics.timing_source = "llama_timings"

    if metrics.completion_tokens is None and chunk_token_estimate > 0:
        metrics.completion_tokens = chunk_token_estimate
    if metrics.prefill_tps is None and metrics.ttft_sec and metrics.prompt_tokens:
        metrics.prefill_tps = metrics.prompt_tokens / metrics.ttft_sec
        metrics.timing_source = metrics.timing_source or "stream_ttft"
    if (
        metrics.gen_tps is None
        and metrics.ttft_sec is not None
        and metrics.total_sec is not None
        and metrics.completion_tokens
    ):
        decode_sec = max(1e-6, metrics.total_sec - metrics.ttft_sec)
        decode_tokens = max(1, metrics.completion_tokens - 1) if metrics.completion_tokens > 1 else 1
        metrics.gen_tps = decode_tokens / decode_sec
        metrics.timing_source = metrics.timing_source or "stream_ttft"
    if metrics.gen_tps is None and metrics.total_sec and metrics.completion_tokens:
        metrics.gen_tps = metrics.completion_tokens / max(1e-6, metrics.total_sec)
        metrics.timing_source = metrics.timing_source or "wall_clock"

    return metrics


def is_ollama_endpoint(base_url: str, timeout: float = 5.0) -> bool:
    try:
        status, data = http_json_get(f"{base_url.rstrip('/')}/api/version", timeout=timeout)
        return status == 200 and isinstance(data, dict) and "version" in data
    except (OSError, http.client.HTTPException, TimeoutError, ValueError) as exc:
        logger.debug("Ollama version probe failed at %s: %s", base_url, exc)
        return False


def query_ollama_ps(base_url: str, timeout: float = 3.0) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        status, data = http_json_get(f"{base_url.rstrip('/')}/api/ps", timeout=timeout)
        if status != 200 or not isinstance(data, dict):
            return out
        for m in data.get("models") or []:
            if not isinstance(m, dict):
                continue
            size = int(m.get("size") or 0)
            vram = int(m.get("size_vram") or 0)
            gpu_pct = round((vram / size) * 100.0, 1) if size > 0 else 0.0
            details = m.get("details") if isinstance(m.get("details"), dict) else {}
            out.append(
                {
                    "name": str(m.get("name") or m.get("model") or ""),
                    "size_bytes": size,
                    "size_vram_bytes": vram,
                    "gpu_pct": gpu_pct,
                    "context_length": m.get("context_length"),
                    "quant": str(details.get("quantization_level") or ""),
                }
            )
    except (OSError, http.client.HTTPException, TimeoutError, ValueError) as exc:
        logger.debug("Ollama /api/ps failed at %s: %s", base_url, exc)
    return out


def unload_ollama_model(base_url: str, model_name: str, timeout: float = 10.0) -> bool:
    try:
        status, _ = http_json_post(
            f"{base_url.rstrip('/')}/api/generate",
            {"model": model_name, "keep_alive": 0},
            timeout=timeout,
        )
        return status == 200
    except (OSError, http.client.HTTPException, TimeoutError, ValueError) as exc:
        logger.debug("Ollama unload failed for %s: %s", model_name, exc)
        return False


def run_ollama_chat_stream(
    base_url: str,
    prompt: str,
    ctx_size: int,
    max_tokens: int,
    model_name: str,
    timeout: float,
    no_think: bool = False,
) -> CompletionMetrics:
    url = f"{base_url.rstrip('/')}/api/chat"
    payload: dict[str, Any] = {
        "model": model_name,
        "messages": [{"role": "user", "content": prompt}],
        "stream": True,
        "keep_alive": "5m",
        "options": {"num_ctx": ctx_size, "num_predict": max_tokens, "temperature": 0.0},
    }
    if no_think:
        payload["think"] = False

    metrics = CompletionMetrics()
    conn, path = _open_http_connection(url, timeout)
    t_start = time.perf_counter()
    t_first_token: float | None = None
    final_obj: dict[str, Any] | None = None

    try:
        conn.request(
            "POST",
            path,
            body=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/x-ndjson, application/json"},
        )
        resp = conn.getresponse()
        metrics.http_status = resp.status
        if resp.status != 200:
            err_raw = resp.read(4096).decode("utf-8", errors="replace").strip()
            metrics.error_message = f"HTTP {resp.status}: {err_raw[:240]}"
            metrics.total_sec = time.perf_counter() - t_start
            return metrics

        while True:
            raw_line = resp.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if obj.get("error"):
                metrics.error_message = str(obj["error"])[:240]
                metrics.total_sec = time.perf_counter() - t_start
                return metrics
            msg = obj.get("message") or {}
            if isinstance(msg, dict) and (msg.get("content") or msg.get("thinking")):
                if t_first_token is None:
                    t_first_token = time.perf_counter()
            if obj.get("done") is True:
                final_obj = obj
                break
        metrics.total_sec = time.perf_counter() - t_start
    except (socket.timeout, TimeoutError):
        metrics.http_status = 0
        metrics.error_message = f"TIMEOUT ({timeout:.0f}s)"
        metrics.total_sec = time.perf_counter() - t_start
        return metrics
    except (http.client.HTTPException, ConnectionError, OSError) as exc:
        metrics.http_status = 0
        metrics.error_message = f"CONNECTION_ERROR: {exc}"
        metrics.total_sec = time.perf_counter() - t_start
        return metrics
    finally:
        conn.close()

    if t_first_token is not None:
        metrics.ttft_sec = max(1e-6, t_first_token - t_start)

    if isinstance(final_obj, dict):
        p_cnt = final_obj.get("prompt_eval_count")
        p_dur_ns = final_obj.get("prompt_eval_duration")
        e_cnt = final_obj.get("eval_count")
        e_dur_ns = final_obj.get("eval_duration")
        if p_cnt is not None and int(p_cnt) > 0:
            metrics.prompt_tokens = int(p_cnt)
        if e_cnt is not None and int(e_cnt) > 0:
            metrics.completion_tokens = int(e_cnt)
        if p_cnt and p_dur_ns and int(p_dur_ns) > 0:
            metrics.prefill_tps = float(p_cnt) / (float(p_dur_ns) / 1e9)
            metrics.timing_source = "ollama_native"
        if e_cnt and e_dur_ns and int(e_dur_ns) > 0:
            metrics.gen_tps = float(e_cnt) / (float(e_dur_ns) / 1e9)
            metrics.timing_source = "ollama_native"

    return metrics


def detect_flash_attn_style(llama_bin: str) -> str:
    try:
        proc = subprocess.run(
            [llama_bin, "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
            **subprocess_no_window_kwargs(),
        )
        help_text = proc.stdout + "\n" + proc.stderr
        if re.search(r"--flash-attn[^\n]*on\|off", help_text, re.IGNORECASE):
            return "valued"
        if "--flash-attn" in help_text:
            return "flag"
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("llama-server --help probe failed: %s", exc)
    return "valued"


class LlamaServerManager:
    """Spawns and cleanly stops llama-server for a specific (ctx, kv_k, kv_v) configuration."""

    def __init__(
        self,
        binary: str,
        model_path: str,
        port: int,
        ctx_size: int,
        kv_k: str,
        kv_v: str,
        flash_attn: str,
        flash_attn_style: str,
        gpu_layers: int,
        extra_args: list[str],
    ) -> None:
        self.binary = binary
        self.model_path = model_path
        self.port = port
        self.ctx_size = ctx_size
        self.kv_k = kv_k
        self.kv_v = kv_v
        self.flash_attn = flash_attn
        self.flash_attn_style = flash_attn_style
        self.gpu_layers = gpu_layers
        self.extra_args = extra_args
        self.proc: subprocess.Popen[str] | None = None
        self._logs: collections.deque[str] = collections.deque(maxlen=80)
        self._log_thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def build_command(self) -> list[str]:
        cmd = [
            self.binary,
            "-m",
            self.model_path,
            "--host",
            "127.0.0.1",
            "--port",
            str(self.port),
            "-c",
            str(self.ctx_size),
            "-np",
            "1",
            "-ngl",
            str(self.gpu_layers),
            "-ctk",
            self.kv_k,
            "-ctv",
            self.kv_v,
        ]
        if self.flash_attn and self.flash_attn != "none":
            if self.flash_attn_style == "valued":
                cmd.extend(["-fa", self.flash_attn])
            elif self.flash_attn == "on":
                cmd.append("-fa")
        cmd.extend(self.extra_args)
        return cmd

    def _drain_logs(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        for line in self.proc.stdout:
            self._logs.append(line.rstrip())

    def recent_logs(self, n: int = 12) -> str:
        return "\n".join(list(self._logs)[-n:])

    def start_and_wait(self, startup_timeout: float) -> tuple[bool, str]:
        try:
            self.proc = subprocess.Popen(
                self.build_command(),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                **subprocess_no_window_kwargs(),
            )
        except OSError as exc:
            return False, f"failed to launch llama-server: {exc}"

        self._log_thread = threading.Thread(target=self._drain_logs, daemon=True)
        self._log_thread.start()

        deadline = time.monotonic() + startup_timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                logs = self.recent_logs(20)
                if looks_like_oom(logs):
                    return False, f"OOM: server exited during load (code {self.proc.returncode})"
                last_line = self._logs[-1] if self._logs else f"exit code {self.proc.returncode}"
                return False, f"server exited (code {self.proc.returncode}): {last_line[:140]}"
            try:
                status, data = http_json_get(f"{self.base_url}/health", timeout=2.0)
                if status == 200:
                    if isinstance(data, dict) and data.get("status") == "loading model":
                        time.sleep(0.4)
                        continue
                    time.sleep(0.35)
                    return True, "ok"
            except (OSError, http.client.HTTPException, TimeoutError, ValueError):
                pass
            time.sleep(0.4)

        return False, f"TIMEOUT: llama-server not ready within {startup_timeout:.0f}s"

    def stop(self, gpu: GpuDevice | None = None, idle_vram: int | None = None) -> None:
        if self.proc is None:
            return
        try:
            if self.proc.poll() is None:
                if platform.system() == "Windows":
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(self.proc.pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=5,
                        check=False,
                        **subprocess_no_window_kwargs(),
                    )
                if self.proc.poll() is None:
                    self.proc.terminate()
                try:
                    self.proc.wait(timeout=6.0)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=4.0)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("Error stopping llama-server process: %s", exc)
        finally:
            self.proc = None

        if gpu is not None and idle_vram is not None:
            wait_until = time.monotonic() + 4.0
            while time.monotonic() < wait_until:
                snap = gpu.read()
                if snap is not None and snap.vram_used <= idle_vram + 256 * MIB:
                    break
                time.sleep(0.2)
        else:
            time.sleep(0.4)
