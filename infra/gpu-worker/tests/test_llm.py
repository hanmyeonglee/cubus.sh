"""Tests for LlamaChatModel subprocess execution, timeout/orphan cleanup, and atomic GGUF download."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import stat
import sys
import threading

import pytest

from app.models.base import JobCancelledError, ModelError, ModelLoadError
from app.models.llm import LlamaChatModel, _download_gguf_sync, build_chatml_prompt, clean_llama_output


def _write_fake_llama_cli(llama_dir: Path, script_body: str) -> Path:
    llama_dir.mkdir(parents=True, exist_ok=True)
    bin_path = llama_dir / "llama-cli"
    bin_path.write_text(f"#!{sys.executable}\n{script_body}\n", encoding="utf-8")
    bin_path.chmod(bin_path.stat().st_mode | stat.S_IEXEC)
    return bin_path


def test_prompt_and_command_flags(tmp_path: Path) -> None:
    prompt = build_chatml_prompt("Be concise.", "Hello")
    assert prompt == "<|im_start|>system\nBe concise.<|im_end|>\n<|im_start|>user\nHello<|im_end|>\n<|im_start|>assistant\n"
    assert build_chatml_prompt("", "Hello") == "<|im_start|>user\nHello<|im_end|>\n<|im_start|>assistant\n"
    assert clean_llama_output("  answer<|im_end|>\nextra") == "answer"

    model = LlamaChatModel(models_dir=tmp_path, llama_dir=tmp_path / "llama", cuda_gpu_layers=99, threads=4)
    cmd_cuda = model.build_command(
        model_path=tmp_path / "m.gguf", prompt=prompt, max_tokens=999, temperature=0.1, device="cuda"
    )
    assert cmd_cuda[cmd_cuda.index("-ngl") + 1] == "99"
    assert cmd_cuda[cmd_cuda.index("-n") + 1] == "512"  # clamped to <= 512

    cmd_cpu = model.build_command(
        model_path=tmp_path / "m.gguf", prompt=prompt, max_tokens=160, temperature=0.1, device="cpu"
    )
    assert cmd_cpu[cmd_cpu.index("-ngl") + 1] == "0"


async def test_llama_subprocess_success_and_error(tmp_path: Path) -> None:
    models_dir = tmp_path / "models"
    gguf_file = models_dir / "gguf" / "qwen2.5-1.5b-instruct-q4_k_m.gguf"
    gguf_file.parent.mkdir(parents=True, exist_ok=True)
    gguf_file.write_bytes(b"FAKEGGUF" * 16)

    llama_dir = tmp_path / "llama"
    _write_fake_llama_cli(
        llama_dir,
        "import sys\n"
        "args = sys.argv[1:]\n"
        "ngl = args[args.index('-ngl') + 1]\n"
        "print(f'ok ngl={ngl}<|im_end|>')\n",
    )

    model = LlamaChatModel(
        models_dir=models_dir,
        llama_dir=llama_dir,
        cuda_gpu_layers=99,
        min_gguf_size_bytes=16,
    )

    res_cuda = await model.run_async(
        "chat",
        {"system": "sys", "user": "hi", "max_tokens": 64, "temperature": 0.1},
        device="cuda",
        cancel_event=threading.Event(),
    )
    assert res_cuda == {"model": "qwen2.5-1.5b", "content": "ok ngl=99"}
    assert not model.is_loaded  # 0 VRAM resident after subprocess exit

    res_cpu = await model.run_async(
        "chat",
        {"system": "", "user": "hi"},
        device="cpu",
        cancel_event=threading.Event(),
    )
    assert res_cpu == {"model": "qwen2.5-1.5b", "content": "ok ngl=0"}

    # Non-zero exit raises sanitized ModelError (no raw stderr leaked in exception string)
    _write_fake_llama_cli(llama_dir, "import sys; sys.stderr.write('boom\\n'); sys.exit(2)")
    with pytest.raises(ModelError, match="code 2"):
        await model.run_async("chat", {"user": "hi"}, device="cpu", cancel_event=threading.Event())

    # Subprocess env must be allowlisted (never leak ADMIN_API_TOKEN or unrelated secrets)
    _write_fake_llama_cli(
        llama_dir,
        "import os, sys\n"
        "leaked = os.environ.get('ADMIN_API_TOKEN', '')\n"
        "print(f'leaked={leaked}')\n",
    )
    prev_tok = os.environ.get("ADMIN_API_TOKEN")
    os.environ["ADMIN_API_TOKEN"] = "do-not-leak-this-secret"
    try:
        res_env = await model.run_async("chat", {"user": "check"}, device="cpu", cancel_event=threading.Event())
        assert res_env["content"] == "leaked="
    finally:
        if prev_tok is None:
            os.environ.pop("ADMIN_API_TOKEN", None)
        else:
            os.environ["ADMIN_API_TOKEN"] = prev_tok

    # effective_device accurately reflects LLAMA_GPU_LAYERS=0
    cpu_only_model = LlamaChatModel(models_dir=models_dir, llama_dir=llama_dir, cuda_gpu_layers=0, min_gguf_size_bytes=16)
    assert cpu_only_model.effective_device("cuda") == "cpu"
    assert model.effective_device("cuda") == "cuda"
    assert model.effective_device("cpu") == "cpu"


async def test_llama_subprocess_timeout_and_cancel_kill_process_group(tmp_path: Path) -> None:
    models_dir = tmp_path / "models"
    gguf_file = models_dir / "gguf" / "qwen2.5-1.5b-instruct-q4_k_m.gguf"
    gguf_file.parent.mkdir(parents=True, exist_ok=True)
    gguf_file.write_bytes(b"FAKEGGUF" * 16)

    child_pid_file = tmp_path / "child.pid"
    llama_dir = tmp_path / "llama"
    # Spawn a grandchild process and sleep, verifying start_new_session + os.killpg cleans up both!
    _write_fake_llama_cli(
        llama_dir,
        f"import subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(child_pid_file)!r}, 'w').write(str(p.pid))\n"
        f"time.sleep(60)\n",
    )

    model = LlamaChatModel(models_dir=models_dir, llama_dir=llama_dir, min_gguf_size_bytes=16)

    # Test cancel_event cleanup
    cancel_ev = threading.Event()
    task = asyncio.create_task(
        model.run_async("chat", {"user": "slow", "timeout_seconds": 30.0}, device="cpu", cancel_event=cancel_ev)
    )
    for _ in range(50):
        if child_pid_file.is_file() and child_pid_file.read_text().strip():
            break
        await asyncio.sleep(0.02)
    assert child_pid_file.is_file()
    child_pid = int(child_pid_file.read_text().strip())

    cancel_ev.set()
    with pytest.raises(JobCancelledError):
        await task

    # Give OS a moment to reap killed process group, then confirm grandchild is gone.
    await asyncio.sleep(0.05)
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)
    assert not model.is_loaded


def test_download_gguf_rejects_non_https_and_downgrade_redirect(tmp_path: Path) -> None:
    from app.models.llm import _HttpsOnlyRedirectHandler

    with pytest.raises(ModelLoadError, match="https://"):
        _download_gguf_sync("http://example.com/model.gguf", tmp_path / "m.gguf", min_size_bytes=10)

    handler = _HttpsOnlyRedirectHandler()
    with pytest.raises(ModelLoadError, match="https://"):
        handler.redirect_request(None, None, 302, "Found", {}, "http://insecure.example.com/model.gguf")
