"""Qwen2.5-1.5B-Instruct Q4_K_M chat adapter powered by llama-cli subprocess."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from pathlib import Path
import signal
import tempfile
import threading
from typing import Any
import urllib.parse
import urllib.request

from app.config import (
    DEFAULT_LLAMA_GPU_LAYERS,
    DEFAULT_LLAMA_MODEL_FILENAME,
    DEFAULT_LLAMA_MODEL_URL,
    DEFAULT_LLAMA_THREADS,
)
from app.models.base import JobCancelledError, ModelError, ModelLoadError

_logger = logging.getLogger(__name__)

MIN_GGUF_SIZE_BYTES = 500_000_000  # ~1.0 GB for Qwen2.5-1.5B Q4_K_M
MAX_GGUF_SIZE_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB hard download cap
MAX_CHAT_TOKENS = 512
MAX_CHAT_TIMEOUT_SECONDS = 60.0
MAX_STDOUT_BYTES = 1 << 20  # 1 MiB safety cap
MAX_STDERR_BYTES = 64 << 10  # 64 KiB safety cap

_SUBPROCESS_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "TMPDIR",
    "HOME",
    "OMP_NUM_THREADS",
    "CUDA_VISIBLE_DEVICES",
    "NVIDIA_VISIBLE_DEVICES",
    "NVIDIA_DRIVER_CAPABILITIES",
    "LANG",
    "LC_ALL",
)


def build_chatml_prompt(system: str, user: str) -> str:
    """Format system + user messages into Qwen2.5 ChatML format."""
    parts: list[str] = []
    if system:
        parts.append(f"<|im_start|>system\n{system}<|im_end|>\n")
    parts.append(f"<|im_start|>user\n{user}<|im_end|>\n")
    parts.append("<|im_start|>assistant\n")
    return "".join(parts)


def clean_llama_output(raw: str) -> str:
    """Strip common llama-cli end-of-turn / interactive prompt artifacts."""
    text = raw
    for marker in ("<|im_end|>", "<|endoftext|>", "> EOF by user"):
        if marker in text:
            text = text.split(marker, 1)[0]
    return text.strip()


def _validate_https_url(url: str) -> None:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ModelLoadError(f"GGUF model download URL must use https:// (got {url!r}).")


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject any HTTP redirect that downgrades away from https://."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        _validate_https_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _verify_file_sha256(path: Path, expected_sha256: str) -> bool:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower() == expected_sha256.lower()


def _download_gguf_sync(
    url: str,
    dest: Path,
    *,
    min_size_bytes: int = MIN_GGUF_SIZE_BYTES,
    max_size_bytes: int = MAX_GGUF_SIZE_BYTES,
    expected_sha256: str = "",
    timeout: float = 30.0,
    cancel_event: threading.Event | None = None,
) -> Path:
    """Atomically download a GGUF file into dest with HTTPS-only redirects, size cap, optional SHA-256, and cancellation."""
    _validate_https_url(url)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and dest.stat().st_size >= min_size_bytes:
        if not expected_sha256 or _verify_file_sha256(dest, expected_sha256):
            return dest
        _logger.warning("Cached GGUF %s failed SHA-256 check; re-downloading.", dest)

    opener = urllib.request.build_opener(_HttpsOnlyRedirectHandler())
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.part.", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "cubus-gpu-worker/0.1"})
        written = 0
        hasher = hashlib.sha256() if expected_sha256 else None
        with os.fdopen(fd, "wb") as out_fh:
            with opener.open(req, timeout=timeout) as resp:
                final_url = resp.geturl()
                if final_url:
                    _validate_https_url(final_url)
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise JobCancelledError("GGUF download cancelled.")
                    chunk = resp.read(1 << 20)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > max_size_bytes:
                        raise ModelLoadError(
                            f"Downloaded GGUF {dest.name} exceeded maximum allowed size ({max_size_bytes} bytes)."
                        )
                    out_fh.write(chunk)
                    if hasher is not None:
                        hasher.update(chunk)
            out_fh.flush()
            os.fsync(out_fh.fileno())
        if written < min_size_bytes:
            raise ModelLoadError(
                f"Downloaded GGUF {dest.name} is unexpectedly small ({written} bytes < {min_size_bytes})."
            )
        if hasher is not None:
            actual = hasher.hexdigest().lower()
            if actual != expected_sha256.lower():
                raise ModelLoadError(
                    f"Downloaded GGUF {dest.name} SHA-256 mismatch (got {actual}, expected {expected_sha256.lower()})."
                )
        os.replace(tmp_path, dest)
        return dest
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _build_subprocess_env(llama_dir: Path) -> dict[str, str]:
    """Construct a minimal allowlisted environment for llama-cli (never leaks parent secrets)."""
    env: dict[str, str] = {}
    for key in _SUBPROCESS_ENV_ALLOWLIST:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    existing_ld = os.environ.get("LD_LIBRARY_PATH", "")
    env["LD_LIBRARY_PATH"] = f"{llama_dir}:{existing_ld}" if existing_ld else str(llama_dir)
    return env


async def _read_stream_bounded(stream: asyncio.StreamReader | None, max_bytes: int) -> bytes:
    """Drain an asyncio pipe while retaining at most ``max_bytes`` in memory."""
    if stream is None:
        return b""
    buf = bytearray()
    while True:
        chunk = await stream.read(16_384)
        if not chunk:
            break
        remaining = max_bytes - len(buf)
        if remaining > 0:
            buf.extend(chunk[:remaining])
    return bytes(buf)


async def _terminate_process_group(proc: asyncio.subprocess.Process) -> None:
    """Force-kill a subprocess (and its session process group) and await exit unconditionally."""
    if proc.returncode is None:
        try:
            if hasattr(os, "killpg") and proc.pid:
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except ProcessLookupError:
            pass
        except PermissionError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
    try:
        await asyncio.shield(proc.wait())
    except BaseException:
        try:
            await proc.wait()
        except Exception:
            pass


class LlamaChatModel:
    """Subprocess-based Qwen2.5-1.5B-Instruct Q4_K_M chat model using llama-cli.

    Because llama-cli runs in an isolated subprocess, 100% of its VRAM and RAM is reclaimed
    immediately when the process exits. The scheduler unloads any resident PyTorch model
    before running this adapter so total VRAM never exceeds 3 GB.
    """

    model_id: str = "qwen2.5-1.5b"
    aliases: tuple[str, ...] = ("qwen2.5-1.5b-instruct-q4_k_m",)
    capabilities: tuple[str, ...] = ("chat",)
    dim: int | None = None
    is_subprocess: bool = True

    def __init__(
        self,
        *,
        models_dir: Path,
        llama_dir: Path = Path("/opt/llama"),
        model_url: str = DEFAULT_LLAMA_MODEL_URL,
        model_filename: str = DEFAULT_LLAMA_MODEL_FILENAME,
        model_sha256: str = "",
        cuda_gpu_layers: int = DEFAULT_LLAMA_GPU_LAYERS,
        threads: int = DEFAULT_LLAMA_THREADS,
        min_gguf_size_bytes: int = MIN_GGUF_SIZE_BYTES,
        max_gguf_size_bytes: int = MAX_GGUF_SIZE_BYTES,
    ) -> None:
        self._gguf_dir = models_dir / "gguf"
        self._llama_dir = llama_dir
        self._model_url = model_url
        self._model_filename = model_filename
        self._model_sha256 = model_sha256.strip().lower()
        self._cuda_gpu_layers = max(0, int(cuda_gpu_layers))
        self._threads = max(1, int(threads))
        self._min_gguf_size_bytes = max(1, int(min_gguf_size_bytes))
        self._max_gguf_size_bytes = max(self._min_gguf_size_bytes, int(max_gguf_size_bytes))
        self._download_lock = threading.Lock()
        self._running_device: str | None = None

    @property
    def is_loaded(self) -> bool:
        return self._running_device is not None

    @property
    def loaded_device(self) -> str | None:
        return self._running_device

    @property
    def requested_device(self) -> str | None:
        return self._running_device

    @property
    def model_path(self) -> Path:
        return self._gguf_dir / self._model_filename

    @property
    def llama_bin(self) -> Path:
        return self._llama_dir / "llama-cli"

    def effective_device(self, requested_device: str) -> str:
        """Report the actual execution device based on configured GPU layers."""
        if requested_device == "cuda" and self._cuda_gpu_layers > 0:
            return "cuda"
        return "cpu"

    def load(self, device: str) -> None:
        del device

    def unload(self) -> None:
        self._running_device = None

    def ensure_model_sync(self, *, cancel_event: threading.Event | None = None) -> Path:
        dst = self.model_path
        if dst.is_file() and dst.stat().st_size >= self._min_gguf_size_bytes:
            if not self._model_sha256 or _verify_file_sha256(dst, self._model_sha256):
                return dst
        with self._download_lock:
            if dst.is_file() and dst.stat().st_size >= self._min_gguf_size_bytes:
                if not self._model_sha256 or _verify_file_sha256(dst, self._model_sha256):
                    return dst
            return _download_gguf_sync(
                self._model_url,
                dst,
                min_size_bytes=self._min_gguf_size_bytes,
                max_size_bytes=self._max_gguf_size_bytes,
                expected_sha256=self._model_sha256,
                cancel_event=cancel_event,
            )

    def build_command(
        self,
        *,
        model_path: Path,
        prompt: str,
        max_tokens: int,
        temperature: float,
        device: str,
    ) -> list[str]:
        ngl = self._cuda_gpu_layers if device == "cuda" else 0
        clamped_tokens = max(1, min(int(max_tokens), MAX_CHAT_TOKENS))
        clamped_temp = max(0.0, min(float(temperature), 2.0))
        return [
            str(self.llama_bin),
            "-m",
            str(model_path),
            "-p",
            prompt,
            "-n",
            str(clamped_tokens),
            "--temp",
            f"{clamped_temp:.4f}",
            "-t",
            str(self._threads),
            "-ngl",
            str(ngl),
            "--no-display-prompt",
            "--single-turn",
            "--log-disable",
        ]

    def run(
        self,
        operation: str,
        payload: dict[str, Any],
        *,
        device: str,
        cancel_event: threading.Event,
    ) -> dict[str, Any]:
        raise NotImplementedError("LlamaChatModel must be invoked via run_async().")

    async def run_async(
        self,
        operation: str,
        payload: dict[str, Any],
        *,
        device: str,
        cancel_event: threading.Event,
    ) -> dict[str, Any]:
        if operation != "chat":
            raise ValueError(f"Unsupported operation {operation!r} for {self.model_id}.")
        if not self.llama_bin.is_file():
            raise ModelLoadError(f"llama-cli binary not found at {self.llama_bin}")
        if cancel_event.is_set():
            raise JobCancelledError("qwen2.5-1.5b chat cancelled before start.")

        model_path = await asyncio.to_thread(self.ensure_model_sync, cancel_event=cancel_event)
        if cancel_event.is_set():
            raise JobCancelledError("qwen2.5-1.5b chat cancelled after model check.")

        system = str(payload.get("system", ""))
        user = str(payload["user"])
        max_tokens = min(MAX_CHAT_TOKENS, max(1, int(payload.get("max_tokens", 160))))
        temperature = float(payload.get("temperature", 0.1))
        timeout = min(MAX_CHAT_TIMEOUT_SECONDS, max(1.0, float(payload.get("timeout_seconds", MAX_CHAT_TIMEOUT_SECONDS))))

        prompt = build_chatml_prompt(system, user)
        cmd = self.build_command(
            model_path=model_path,
            prompt=prompt,
            max_tokens=max_tokens,
            temperature=temperature,
            device=device,
        )
        env = _build_subprocess_env(self._llama_dir)

        self._running_device = self.effective_device(device)
        proc: asyncio.subprocess.Process | None = None
        reader_task: asyncio.Task[tuple[bytes, bytes, int]] | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                start_new_session=True,
            )

            async def _drain_and_wait(p: asyncio.subprocess.Process) -> tuple[bytes, bytes, int]:
                out_bytes, err_bytes = await asyncio.gather(
                    _read_stream_bounded(p.stdout, MAX_STDOUT_BYTES),
                    _read_stream_bounded(p.stderr, MAX_STDERR_BYTES),
                )
                rc = await p.wait()
                return out_bytes, err_bytes, rc

            reader_task = asyncio.create_task(_drain_and_wait(proc))
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            while not reader_task.done():
                if cancel_event.is_set():
                    await _terminate_process_group(proc)
                    raise JobCancelledError("qwen2.5-1.5b chat cancelled.")
                remaining = deadline - loop.time()
                if remaining <= 0:
                    await _terminate_process_group(proc)
                    raise asyncio.TimeoutError(f"llama-cli timed out after {timeout:.1f}s.")
                try:
                    await asyncio.wait_for(asyncio.shield(reader_task), timeout=min(0.1, remaining))
                except asyncio.TimeoutError:
                    continue

            stdout_bytes, stderr_bytes, returncode = reader_task.result()
            if returncode != 0:
                err_tail = stderr_bytes.decode("utf-8", errors="replace").strip()[-300:]
                _logger.warning("llama-cli exited with code %d: %s", returncode, err_tail)
                raise ModelError(f"llama-cli exited with code {returncode}")

            content = clean_llama_output(stdout_bytes.decode("utf-8", errors="replace"))
            return {"model": self.model_id, "content": content}
        except BaseException:
            if proc is not None and proc.returncode is None:
                await _terminate_process_group(proc)
            raise
        finally:
            if reader_task is not None and not reader_task.done():
                reader_task.cancel()
                await asyncio.gather(reader_task, return_exceptions=True)
            self._running_device = None
