"""Internal Inference HTTP API (:8080, served on internal-only gpu network)."""

from __future__ import annotations

import asyncio
import base64
import binascii
import io
import json
import logging
from typing import Any
import warnings

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
import numpy as np
from PIL import Image
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import APP_VERSION
from app.models.base import InputTooLongError, JobCancelledError, ModelError
from app.queue import (
    GpuScheduler,
    JobTimeoutError,
    QueueFullError,
    SchedulerUnavailableError,
    UnknownModelError,
)
from app.schemas import (
    MAX_AUDIO_BODY_BYTES,
    MAX_AUDIO_DURATION_SECONDS,
    MAX_CHAT_BODY_BYTES,
    MAX_CLASSIFY_BODY_BYTES,
    MAX_IMAGE_BATCH_PIXELS,
    MAX_IMAGE_BODY_BYTES,
    MAX_IMAGE_PIXELS,
    MAX_TEXT_BODY_BYTES,
    ChatRequest,
    ChatResponse,
    ClassifyRequest,
    ClassifyResponse,
    EmbedAudioRequest,
    EmbedImageRequest,
    EmbedResponse,
    EmbedTextRequest,
    ModelsResponse,
    PriorityLevel,
    make_error_payload,
)

_logger = logging.getLogger(__name__)

# Enforce pixel-bomb protection globally on Pillow as well as explicitly per decoded image.
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
_ALLOWED_IMAGE_FORMATS: tuple[str, ...] = ("JPEG", "PNG", "WEBP")

_POST_BODY_LIMITS: dict[str, int] = {
    "/v1/embed/text": MAX_TEXT_BODY_BYTES,
    "/v1/embed/image": MAX_IMAGE_BODY_BYTES,
    "/v1/embed/audio": MAX_AUDIO_BODY_BYTES,
    "/v1/classify": MAX_CLASSIFY_BODY_BYTES,
    "/v1/chat": MAX_CHAT_BODY_BYTES,
}


class PayloadDecodeError(ValueError):
    """Raised when base64 image or audio payloads fail decoding or safety bounds."""


def _error_response(
    status_code: int,
    message: str,
    error_type: str,
    code: str,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=make_error_payload(message, error_type, code),
        headers=headers,
    )


async def _send_raw_json_error(
    send: Any,
    status_code: int,
    message: str,
    error_type: str,
    code: str,
) -> None:
    body = json.dumps(make_error_payload(message, error_type, code), separators=(",", ":")).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status_code,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"cache-control", b"no-store"),
                (b"x-content-type-options", b"nosniff"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body, "more_body": False})


class _BodyLimitMiddleware:
    """Enforce strict per-endpoint body size caps before JSON parsing or base64 decoding."""

    def __init__(self, app: Any, limits: dict[str, int] | None = None) -> None:
        self._app = app
        self._limits = dict(_POST_BODY_LIMITS if limits is None else limits)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or str(scope.get("method", "")).upper() != "POST":
            await self._app(scope, receive, send)
            return

        limit = self._limits.get(str(scope.get("path", "")))
        if limit is None:
            await self._app(scope, receive, send)
            return

        cl_headers = [val for name, val in scope.get("headers", ()) if name.lower() == b"content-length"]
        if len(cl_headers) > 1:
            await _send_raw_json_error(
                send, 400, "Invalid Content-Length header.", "invalid_request_error", "invalid_content_length"
            )
            return
        if len(cl_headers) == 1:
            cl_str = cl_headers[0].decode("latin-1").strip()
            if not cl_str.isascii() or not cl_str.isdigit():
                await _send_raw_json_error(
                    send, 400, "Invalid Content-Length header.", "invalid_request_error", "invalid_content_length"
                )
                return
            if int(cl_str) > limit:
                await _send_raw_json_error(
                    send, 413, f"Request body exceeds {limit} byte limit.", "invalid_request_error", "payload_too_large"
                )
                return

        buf = bytearray()
        more_body = True
        while more_body:
            message = await receive()
            msg_type = message.get("type")
            if msg_type == "http.disconnect":
                await _send_raw_json_error(
                    send, 499, "Client disconnected.", "request_cancelled", "request_cancelled"
                )
                return
            if msg_type == "http.request":
                chunk = message.get("body", b"")
                if len(buf) + len(chunk) > limit:
                    await _send_raw_json_error(
                        send,
                        413,
                        f"Request body exceeds {limit} byte limit.",
                        "invalid_request_error",
                        "payload_too_large",
                    )
                    return
                buf.extend(chunk)
                more_body = bool(message.get("more_body", False))

        payload = bytes(buf)
        sent_body = False

        async def replay_receive() -> dict[str, Any]:
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": payload, "more_body": False}
            return await receive()

        await self._app(scope, replay_receive, send)


def decode_images_b64(images_b64: list[str]) -> list[Image.Image]:
    """Decode base64-encoded images into RGB PIL Images while enforcing per-image (25MP) and batch (40MP) guards."""
    decoded_images: list[Image.Image] = []
    total_raw_bytes = 0
    total_pixels = 0
    for idx, b64_str in enumerate(images_b64):
        try:
            raw = base64.b64decode(b64_str.strip(), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise PayloadDecodeError(f"images_b64[{idx}] is not valid base64.") from exc
        if not raw:
            raise PayloadDecodeError(f"images_b64[{idx}] decoded to empty bytes.")
        total_raw_bytes += len(raw)
        if total_raw_bytes > MAX_IMAGE_BODY_BYTES:
            raise PayloadDecodeError("Total decoded image payload exceeds 16 MiB limit.")

        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(io.BytesIO(raw), formats=_ALLOWED_IMAGE_FORMATS) as img:
                    width, height = img.size
                    if width <= 0 or height <= 0:
                        raise PayloadDecodeError(f"images_b64[{idx}] has invalid dimensions.")
                    pixels = width * height
                    if pixels > MAX_IMAGE_PIXELS:
                        raise PayloadDecodeError(
                            f"images_b64[{idx}] exceeds the {MAX_IMAGE_PIXELS:,}-pixel decompression guard "
                            f"({width}x{height} = {pixels:,} pixels)."
                        )
                    total_pixels += pixels
                    if total_pixels > MAX_IMAGE_BATCH_PIXELS:
                        raise PayloadDecodeError(
                            f"Cumulative batch pixel count ({total_pixels:,}) exceeds the "
                            f"{MAX_IMAGE_BATCH_PIXELS:,}-pixel batch limit."
                        )
                    decoded_images.append(img.convert("RGB"))
        except PayloadDecodeError:
            raise
        except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
            raise PayloadDecodeError(
                f"images_b64[{idx}] exceeds the {MAX_IMAGE_PIXELS:,}-pixel decompression guard."
            ) from exc
        except Exception as exc:
            raise PayloadDecodeError(f"images_b64[{idx}] could not be decoded as an image.") from exc
    return decoded_images


def decode_waveforms_f32_b64(waveforms_b64: list[str], sample_rate: int) -> list[np.ndarray[Any, np.dtype[np.float32]]]:
    """Decode base64-encoded little-endian float32 PCM waveforms with strict duration/byte/finiteness bounds."""
    max_samples = sample_rate * MAX_AUDIO_DURATION_SECONDS
    total_raw_bytes = 0
    decoded: list[np.ndarray[Any, np.dtype[np.float32]]] = []
    for idx, b64_str in enumerate(waveforms_b64):
        try:
            raw = base64.b64decode(b64_str.strip(), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise PayloadDecodeError(f"waveforms_f32_b64[{idx}] is not valid base64.") from exc
        if not raw:
            raise PayloadDecodeError(f"waveforms_f32_b64[{idx}] decoded to empty bytes.")
        if len(raw) % 4 != 0:
            raise PayloadDecodeError(
                f"waveforms_f32_b64[{idx}] byte length ({len(raw)}) must be a multiple of 4 (float32 PCM)."
            )
        total_raw_bytes += len(raw)
        if total_raw_bytes > MAX_AUDIO_BODY_BYTES:
            raise PayloadDecodeError("Total decoded waveform payload exceeds 32 MiB limit.")

        sample_count = len(raw) // 4
        if sample_count > max_samples:
            raise PayloadDecodeError(
                f"waveforms_f32_b64[{idx}] has {sample_count:,} samples, exceeding the "
                f"{MAX_AUDIO_DURATION_SECONDS}s limit ({max_samples:,} samples at {sample_rate} Hz)."
            )
        arr = np.frombuffer(raw, dtype="<f4").copy()
        if not bool(np.isfinite(arr).all()):
            raise PayloadDecodeError(f"waveforms_f32_b64[{idx}] contains NaN or Infinity values.")
        decoded.append(arr)
    return decoded


async def _submit_with_disconnect(
    request: Request,
    scheduler: GpuScheduler,
    *,
    model_id: str,
    operation: str,
    payload: dict[str, Any],
    priority: PriorityLevel,
    timeout_seconds: float | None = None,
) -> Any:
    """Submit a job to the scheduler and cancel it promptly if the HTTP client disconnects or outer task cancels."""
    disconnected = False
    submit_task = asyncio.create_task(
        scheduler.submit(
            model_id=model_id,
            operation=operation,
            payload=payload,
            priority=priority,
            timeout_seconds=timeout_seconds,
        )
    )

    async def _watch_disconnect() -> None:
        nonlocal disconnected
        while not submit_task.done():
            if await request.is_disconnected():
                disconnected = True
                submit_task.cancel()
                return
            await asyncio.sleep(0.1)

    watcher = asyncio.create_task(_watch_disconnect())
    try:
        return await submit_task
    except asyncio.CancelledError as exc:
        if not submit_task.done():
            submit_task.cancel()
            await asyncio.gather(submit_task, return_exceptions=True)
        if disconnected:
            raise JobCancelledError("Client disconnected.") from exc
        raise
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
        if not submit_task.done():
            submit_task.cancel()
            await asyncio.gather(submit_task, return_exceptions=True)


def create_inference_app(scheduler: GpuScheduler) -> Any:
    """Build the internal inference HTTP API (:8080)."""
    app = FastAPI(
        title="cubus.sh GPU Worker Inference API",
        version=APP_VERSION,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.scheduler = scheduler

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        return _error_response(
            exc.status_code,
            str(exc.detail),
            "invalid_request_error" if exc.status_code < 500 else "server_error",
            "http_error",
            headers=dict(exc.headers) if exc.headers else None,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
        parts: list[str] = []
        for err in exc.errors():
            loc = ".".join(str(p) for p in err.get("loc", ()) if p != "body")
            msg = str(err.get("msg", "Invalid value"))
            parts.append(f"{loc}: {msg}" if loc else msg)
        return _error_response(422, "; ".join(parts) or "Invalid request payload.", "invalid_request_error", "validation_error")

    @app.exception_handler(Exception)
    async def handle_unexpected(_request: Request, _exc: Exception) -> JSONResponse:
        _logger.exception("Unhandled error in GPU worker inference API")
        return _error_response(500, "Internal inference server error.", "server_error", "internal_error")

    async def _run_endpoint(
        request: Request,
        *,
        model_id: str,
        operation: str,
        payload: dict[str, Any],
        priority: PriorityLevel,
        timeout_seconds: float | None = None,
    ) -> Any:
        try:
            return await _submit_with_disconnect(
                request,
                scheduler,
                model_id=model_id,
                operation=operation,
                payload=payload,
                priority=priority,
                timeout_seconds=timeout_seconds,
            )
        except UnknownModelError as exc:
            return _error_response(400, str(exc), "invalid_request_error", "invalid_model")
        except InputTooLongError as exc:
            return _error_response(422, str(exc), "invalid_request_error", "input_too_long")
        except PayloadDecodeError as exc:
            return _error_response(400, str(exc), "invalid_request_error", "invalid_payload")
        except QueueFullError as exc:
            return _error_response(429, str(exc), "rate_limit_error", "queue_full", headers={"Retry-After": "1"})
        except SchedulerUnavailableError as exc:
            return _error_response(503, str(exc), "server_error", "service_unavailable")
        except (JobTimeoutError, asyncio.TimeoutError) as exc:
            return _error_response(504, str(exc), "server_error", "inference_timeout")
        except JobCancelledError:
            return _error_response(499, "Request cancelled.", "request_cancelled", "request_cancelled")
        except ModelError as exc:
            _logger.warning("Model execution error (%s/%s): %s", model_id, operation, exc)
            return _error_response(500, "Model inference failed.", "server_error", "inference_error")
        except ValueError as exc:
            return _error_response(400, str(exc), "invalid_request_error", "invalid_request")

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/models", response_model=ModelsResponse)
    async def list_models() -> dict[str, Any]:
        return {"models": scheduler.registry.model_cards()}

    @app.get("/v1/status")
    async def get_status() -> dict[str, Any]:
        return scheduler.status_snapshot()

    @app.post("/v1/embed/text", response_model=EmbedResponse)
    async def embed_text(body: EmbedTextRequest, request: Request) -> Any:
        return await _run_endpoint(
            request,
            model_id=body.model,
            operation="embed_text",
            payload={"texts": body.texts},
            priority=body.priority,
        )

    def _preflight_error(model_id: str, operation: str) -> JSONResponse | None:
        try:
            scheduler.preflight(model_id=model_id, operation=operation)
        except UnknownModelError as exc:
            return _error_response(400, str(exc), "invalid_request_error", "invalid_model")
        except QueueFullError as exc:
            return _error_response(429, str(exc), "rate_limit_error", "queue_full", headers={"Retry-After": "1"})
        except SchedulerUnavailableError as exc:
            return _error_response(503, str(exc), "server_error", "service_unavailable")
        return None

    @app.post("/v1/embed/image", response_model=EmbedResponse)
    async def embed_image(body: EmbedImageRequest, request: Request) -> Any:
        if body.texts is not None:
            return await _run_endpoint(
                request,
                model_id=body.model,
                operation="embed_image_text",
                payload={"texts": body.texts},
                priority=body.priority,
            )

        assert body.images_b64 is not None
        preflight_err = _preflight_error(body.model, "embed_image")
        if preflight_err is not None:
            return preflight_err
        try:
            images = await asyncio.to_thread(decode_images_b64, body.images_b64)
        except PayloadDecodeError as exc:
            return _error_response(400, str(exc), "invalid_request_error", "invalid_image_payload")

        return await _run_endpoint(
            request,
            model_id=body.model,
            operation="embed_image",
            payload={"images": images},
            priority=body.priority,
        )

    @app.post("/v1/embed/audio", response_model=EmbedResponse)
    async def embed_audio(body: EmbedAudioRequest, request: Request) -> Any:
        if body.texts is not None:
            return await _run_endpoint(
                request,
                model_id=body.model,
                operation="embed_audio_text",
                payload={"texts": body.texts},
                priority=body.priority,
            )

        assert body.waveforms_f32_b64 is not None
        preflight_err = _preflight_error(body.model, "embed_audio")
        if preflight_err is not None:
            return preflight_err
        try:
            waveforms = await asyncio.to_thread(decode_waveforms_f32_b64, body.waveforms_f32_b64, body.sample_rate)
        except PayloadDecodeError as exc:
            return _error_response(400, str(exc), "invalid_request_error", "invalid_audio_payload")

        return await _run_endpoint(
            request,
            model_id=body.model,
            operation="embed_audio",
            payload={"waveforms": waveforms, "sample_rate": body.sample_rate},
            priority=body.priority,
        )

    @app.post("/v1/classify", response_model=ClassifyResponse)
    async def classify(body: ClassifyRequest, request: Request) -> Any:
        items_payload = [
            {
                "text": item.text,
                "labels": item.labels,
                "task": item.task,
                "prompt": item.prompt,
                "multi_label": item.multi_label,
            }
            for item in body.items
        ]
        return await _run_endpoint(
            request,
            model_id=body.model,
            operation="classify",
            payload={"items": items_payload},
            priority=body.priority,
        )

    @app.post("/v1/chat", response_model=ChatResponse)
    async def chat(body: ChatRequest, request: Request) -> Any:
        return await _run_endpoint(
            request,
            model_id=body.model,
            operation="chat",
            payload={
                "system": body.system,
                "user": body.user,
                "max_tokens": body.max_tokens,
                "temperature": body.temperature,
                "timeout_seconds": body.timeout_seconds,
            },
            priority=body.priority,
            timeout_seconds=body.timeout_seconds + 5.0,
        )

    return _BodyLimitMiddleware(app)
