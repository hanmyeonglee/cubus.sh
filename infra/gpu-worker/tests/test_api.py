"""Integration tests for all internal inference HTTP API (:8080) endpoints and DoS bounds."""

from __future__ import annotations

import asyncio
import base64
import io
import threading

import httpx
import numpy as np
from PIL import Image
import pytest

from app.api import create_inference_app
from app.config import RuntimeSettings, RuntimeSettingsStore
from app.queue import GpuScheduler
from tests.fakes import FakeResidentModel, build_fake_registry


def _make_png_b64(width: int = 8, height: int = 8) -> str:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=(12, 34, 56)).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _make_waveform_b64(values: list[float]) -> str:
    arr = np.asarray(values, dtype="<f4")
    return base64.b64encode(arr.tobytes()).decode("ascii")


@pytest.fixture
async def inference_client():
    registry, tracker = build_fake_registry()
    store = RuntimeSettingsStore(RuntimeSettings(high_cooldown_seconds=0, idle_timeout_seconds=0, max_queue_size=8))
    scheduler = GpuScheduler(registry=registry, settings_store=store)
    await scheduler.start()
    app = create_inference_app(scheduler)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://gpu-worker:8080") as client:
        yield client, scheduler, tracker
    await scheduler.stop()


async def test_healthz_models_and_status(inference_client) -> None:
    client, _sched, _tracker = inference_client
    r = await client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}

    r = await client.get("/v1/models")
    assert r.status_code == 200
    ids = [m["id"] for m in r.json()["models"]]
    assert ids == ["bge-m3", "siglip2", "clap", "amber-150m", "bge-m3-zeroshot-v2.0", "qwen2.5-1.5b"]

    r = await client.get("/v1/status")
    assert r.status_code == 200
    body = r.json()
    assert body["loaded_model"] is None
    assert body["queue_depth"] == {"high": 0, "normal": 0, "low": 0, "total": 0}


async def test_embed_text_and_bounds(inference_client) -> None:
    client, _sched, _tracker = inference_client
    r = await client.post("/v1/embed/text", json={"texts": ["hello", "world"], "model": "BAAI/bge-m3", "priority": "high"})
    assert r.status_code == 200
    data = r.json()
    assert data["model"] == "bge-m3"
    assert data["dim"] == 1024
    assert len(data["vectors"]) == 2
    assert len(data["vectors"][0]) == 1024

    # > 64 texts rejected with 422.
    r = await client.post("/v1/embed/text", json={"texts": ["x"] * 65})
    assert r.status_code == 422

    # Unknown model rejected with 400.
    r = await client.post("/v1/embed/text", json={"texts": ["hi"], "model": "unknown-model"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "invalid_model"


async def test_embed_image_text_and_images_and_pixel_bomb_guard(inference_client) -> None:
    client, _sched, _tracker = inference_client

    # Text mode
    r = await client.post("/v1/embed/image", json={"texts": ["pixel art RPG"], "priority": "high"})
    assert r.status_code == 200
    assert r.json()["model"] == "siglip2"
    assert r.json()["dim"] == 768
    assert len(r.json()["vectors"]) == 1

    # Image mode
    r = await client.post("/v1/embed/image", json={"images_b64": [_make_png_b64()], "priority": "low"})
    assert r.status_code == 200
    assert r.json()["model"] == "siglip2"
    assert r.json()["dim"] == 768

    # Mutually exclusive validation
    r = await client.post("/v1/embed/image", json={"texts": ["a"], "images_b64": [_make_png_b64()]})
    assert r.status_code == 422
    r = await client.post("/v1/embed/image", json={})
    assert r.status_code == 422

    # Invalid base64 rejected with 400
    r = await client.post("/v1/embed/image", json={"images_b64": ["not!base64!!!"]})
    assert r.status_code == 400

    # Disallowed image format (e.g., GIF) rejected by format allowlist with 400
    gif_buf = io.BytesIO()
    Image.new("RGB", (8, 8), color=(12, 34, 56)).save(gif_buf, format="GIF")
    gif_b64 = base64.b64encode(gif_buf.getvalue()).decode("ascii")
    r = await client.post("/v1/embed/image", json={"images_b64": [gif_b64]})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "invalid_image_payload"

    # Pixel-bomb guard (> 25MP: 6000x5000 = 30MP PNG compresses to a tiny payload!)
    bomb_buf = io.BytesIO()
    old_limit = Image.MAX_IMAGE_PIXELS
    try:
        Image.MAX_IMAGE_PIXELS = None
        Image.new("L", (6000, 5000), color=0).save(bomb_buf, format="PNG")
    finally:
        Image.MAX_IMAGE_PIXELS = old_limit
    bomb_b64 = base64.b64encode(bomb_buf.getvalue()).decode("ascii")
    r = await client.post("/v1/embed/image", json={"images_b64": [bomb_b64]})
    assert r.status_code == 400
    assert "pixel" in r.json()["error"]["message"].lower()

    # > 32 images rejected with 422
    r = await client.post("/v1/embed/image", json={"images_b64": [_make_png_b64()] * 33})
    assert r.status_code == 422

    # Cumulative batch pixel cap (> 40MP across images individually <= 25MP: 3 x 4000x4000 = 48MP)
    med_b64 = _make_png_b64(4000, 4000)
    r = await client.post("/v1/embed/image", json={"images_b64": [med_b64, med_b64, med_b64]})
    assert r.status_code == 400
    assert "batch pixel" in r.json()["error"]["message"].lower()

    # Preflight model check runs BEFORE base64/image decoding
    r = await client.post("/v1/embed/image", json={"model": "nonexistent", "images_b64": ["not!valid!b64"]})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "invalid_model"


async def test_embed_audio_text_and_waveforms_and_bounds(inference_client) -> None:
    client, _sched, _tracker = inference_client

    # Text mode
    r = await client.post("/v1/embed/audio", json={"texts": ["ambient synthwave"], "priority": "high"})
    assert r.status_code == 200
    assert r.json()["model"] == "clap"
    assert r.json()["dim"] == 512

    # Waveform mode
    wf_b64 = _make_waveform_b64([0.1, -0.2, 0.3, 0.0])
    r = await client.post("/v1/embed/audio", json={"waveforms_f32_b64": [wf_b64], "sample_rate": 48000, "priority": "low"})
    assert r.status_code == 200
    assert r.json()["model"] == "clap"
    assert r.json()["dim"] == 512

    # Non-multiple-of-4 float32 bytes -> 400
    bad_len_b64 = base64.b64encode(b"\x00\x01\x02").decode("ascii")
    r = await client.post("/v1/embed/audio", json={"waveforms_f32_b64": [bad_len_b64]})
    assert r.status_code == 400

    # NaN values -> 400
    nan_b64 = _make_waveform_b64([0.0, float("nan"), 0.1])
    r = await client.post("/v1/embed/audio", json={"waveforms_f32_b64": [nan_b64]})
    assert r.status_code == 400

    # > 16 waveforms -> 422
    r = await client.post("/v1/embed/audio", json={"waveforms_f32_b64": [wf_b64] * 17})
    assert r.status_code == 422

    # Non-48000 Hz sample_rate rejected with 422 (CLAP strictly requires 48kHz)
    r = await client.post("/v1/embed/audio", json={"waveforms_f32_b64": [wf_b64], "sample_rate": 16000})
    assert r.status_code == 422


async def test_classify_choice_compatibility_and_input_too_long(inference_client) -> None:
    client, _sched, _tracker = inference_client

    r = await client.post(
        "/v1/classify",
        json={
            "model": "MLukauskas/amber-150m",
            "items": [
                {
                    "text": "I was charged twice for my order.",
                    "labels": {"billing": "Charges and refunds", "technical": "Outages"},
                    "task": "department",
                    "prompt": "Which team?",
                    "multi_label": False,
                }
            ],
            "priority": "high",
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["model"] == "amber-150m"
    assert len(body["results"]) == 1
    item0 = body["results"][0]
    assert item0["prediction"] == "billing"
    assert item0["probabilities"]["billing"] == pytest.approx(0.75)
    assert [p["label"] for p in item0["predictions"]] == ["billing", "technical"]
    assert body["usage"]["prompt_tokens"] == item0["prompt_tokens"]
    assert body["usage"]["total_tokens"] == item0["prompt_tokens"]

    # bge-m3-zeroshot-v2.0 + multi_label
    r = await client.post(
        "/v1/classify",
        json={
            "model": "bge-m3-zeroshot-v2.0",
            "items": [{"text": "한국어 테스트 문장", "labels": ["뉴스", "광고"], "multi_label": True}],
        },
    )
    assert r.status_code == 200
    assert r.json()["model"] == "bge-m3-zeroshot-v2.0"

    # InputTooLongError -> 422 input_too_long
    r = await client.post(
        "/v1/classify",
        json={"model": "amber-150m", "items": [{"text": "TOO_LONG input", "labels": ["a", "b"]}]},
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "input_too_long"


async def test_chat_endpoint_and_bounds(inference_client) -> None:
    client, _sched, _tracker = inference_client

    r = await client.post(
        "/v1/chat",
        json={
            "model": "qwen2.5-1.5b",
            "system": "Extract metadata.",
            "user": "Song Title [Official MV]",
            "max_tokens": 120,
            "temperature": 0.1,
            "priority": "normal",
        },
    )
    assert r.status_code == 200
    assert r.json() == {"model": "qwen2.5-1.5b", "content": "reply:Song Title [Official MV]"}

    # max_tokens > 512 rejected with 422
    r = await client.post("/v1/chat", json={"user": "hi", "max_tokens": 513})
    assert r.status_code == 422

    # timeout_seconds > 60 rejected with 422
    r = await client.post("/v1/chat", json={"user": "hi", "timeout_seconds": 61.0})
    assert r.status_code == 422

    # NUL byte rejected with 422
    r = await client.post("/v1/chat", json={"user": "bad\x00input"})
    assert r.status_code == 422


async def test_queue_full_returns_429_and_body_limit_returns_413(inference_client) -> None:
    client, sched, _tracker = inference_client

    # Oversized body on /v1/chat (> 256 KiB) rejected by middleware with 413.
    big_payload = b'{"user":"' + (b"a" * (300 * 1024)) + b'"}'
    r = await client.post("/v1/chat", content=big_payload, headers={"content-type": "application/json"})
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "payload_too_large"

    # Queue full -> 429 with Retry-After
    bge = sched.registry.get("bge-m3")
    assert isinstance(bge, FakeResidentModel)
    bge.entered_run = threading.Event()
    bge.run_gate = threading.Event()

    active = asyncio.create_task(client.post("/v1/embed/text", json={"texts": ["hold"]}))
    await asyncio.to_thread(bge.entered_run.wait, 2.0)

    queued = [asyncio.create_task(client.post("/v1/embed/text", json={"texts": [f"q{i}"]})) for i in range(8)]
    await asyncio.sleep(0.05)

    overflow = await client.post("/v1/embed/text", json={"texts": ["too many"]})
    assert overflow.status_code == 429
    assert overflow.headers.get("retry-after") == "1"
    assert overflow.json()["error"]["code"] == "queue_full"

    bge.run_gate.set()
    responses = await asyncio.gather(active, *queued)
    assert all(resp.status_code == 200 for resp in responses)


async def test_outer_task_cancellation_cancels_submit_and_reraises() -> None:
    from app.api import _submit_with_disconnect

    registry, _ = build_fake_registry()
    bge = registry.get("bge-m3")
    assert isinstance(bge, FakeResidentModel)
    bge.entered_run = threading.Event()
    bge.run_gate = threading.Event()

    store = RuntimeSettingsStore(RuntimeSettings(high_cooldown_seconds=0, idle_timeout_seconds=0))
    sched = GpuScheduler(registry=registry, settings_store=store)
    await sched.start()
    try:
        # Occupy the GPU so the next submitted job stays queued.
        hold = asyncio.create_task(
            sched.submit(model_id="bge-m3", operation="embed_text", payload={"texts": ["hold"]}, priority="high")
        )
        await asyncio.to_thread(bge.entered_run.wait, 2.0)

        class _ConnectedRequest:
            async def is_disconnected(self) -> bool:
                return False

        outer = asyncio.create_task(
            _submit_with_disconnect(
                _ConnectedRequest(),  # type: ignore[arg-type]
                sched,
                model_id="bge-m3",
                operation="embed_text",
                payload={"texts": ["queued"]},
                priority="low",
            )
        )
        await asyncio.sleep(0.03)
        assert sched.status_snapshot()["queue_depth"]["total"] == 1

        outer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await outer
        assert sched.status_snapshot()["queue_depth"]["total"] == 0

        bge.run_gate.set()
        await hold
    finally:
        await sched.stop()
