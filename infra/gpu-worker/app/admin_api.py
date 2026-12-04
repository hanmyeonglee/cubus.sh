"""Internal-only Admin API (:9090) for gpu-worker.

Follows the cubus.sh admin.cubus.sh contract:
- Strictly disabled when ``ADMIN_BIND_CIDR`` is unset.
- Binds ONLY to a local interface IP inside ``ADMIN_BIND_CIDR`` (never ``0.0.0.0`` or ``::``).
- Enforces TCP peer IP membership in ``ADMIN_ALLOW_CIDR`` (with ``proxy_headers=False``).
- Enforces constant-time Bearer token auth whenever ``ADMIN_API_TOKEN`` is configured.
- Returns flat JSON from ``GET /admin/v1/settings`` with zero secrets exposed.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import ctypes
from dataclasses import dataclass, field
import hmac
import ipaddress
import json
import logging
import math
import os
import socket
import sys
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect

from app import APP_VERSION
from app.config import (
    DEFAULT_ADMIN_PORT,
    DEFAULT_PORT,
    SETTINGS_SCHEMA,
    RuntimeSettingsStore,
    Settings,
    SettingsValidationError,
)
from app.queue import GpuScheduler

_logger = logging.getLogger(__name__)

MIN_ADMIN_TOKEN_LEN = 16
MAX_ADMIN_BODY_BYTES = 16 << 10  # 16 KiB

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


class _SockAddr(ctypes.Structure):
    _fields_ = [
        ("sa_family", ctypes.c_ushort),
        ("sa_data", ctypes.c_char * 14),
    ]


class _SockAddrIn(ctypes.Structure):
    _fields_ = [
        ("sin_family", ctypes.c_ushort),
        ("sin_port", ctypes.c_uint16),
        ("sin_addr", ctypes.c_ubyte * 4),
        ("sin_zero", ctypes.c_char * 8),
    ]


class _SockAddrIn6(ctypes.Structure):
    _fields_ = [
        ("sin6_family", ctypes.c_ushort),
        ("sin6_port", ctypes.c_uint16),
        ("sin6_flowinfo", ctypes.c_uint32),
        ("sin6_addr", ctypes.c_ubyte * 16),
        ("sin6_scope_id", ctypes.c_uint32),
    ]


class _IfAddrs(ctypes.Structure):
    pass


_IfAddrs._fields_ = [
    ("ifa_next", ctypes.POINTER(_IfAddrs)),
    ("ifa_name", ctypes.c_char_p),
    ("ifa_flags", ctypes.c_uint),
    ("ifa_addr", ctypes.POINTER(_SockAddr)),
    ("ifa_netmask", ctypes.POINTER(_SockAddr)),
    ("ifa_ifu", ctypes.c_void_p),
    ("ifa_data", ctypes.c_void_p),
]


def _load_libc() -> ctypes.CDLL:
    for lib_name in ("libc.so.6", None):
        try:
            lib = ctypes.CDLL(lib_name, use_errno=True)
        except OSError:
            continue
        if hasattr(lib, "getifaddrs") and hasattr(lib, "freeifaddrs"):
            lib.getifaddrs.argtypes = [ctypes.POINTER(ctypes.POINTER(_IfAddrs))]
            lib.getifaddrs.restype = ctypes.c_int
            lib.freeifaddrs.argtypes = [ctypes.POINTER(_IfAddrs)]
            lib.freeifaddrs.restype = None
            return lib
    raise RuntimeError("Unable to load libc getifaddrs/freeifaddrs for ADMIN_BIND_CIDR resolution.")


def _unmap_ip(addr: IPAddress) -> IPAddress:
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def list_interface_ips() -> list[IPAddress]:
    """Enumerate assigned local interface IP addresses using Linux ``getifaddrs``."""
    if not sys.platform.startswith("linux"):
        raise RuntimeError(
            f"ADMIN_BIND_CIDR interface resolution is supported on Linux only (got {sys.platform!r})."
        )

    libc = _load_libc()
    head = ctypes.POINTER(_IfAddrs)()
    if libc.getifaddrs(ctypes.byref(head)) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))

    addrs: list[IPAddress] = []
    try:
        cur = head
        while cur:
            ifa = cur.contents
            if ifa.ifa_addr:
                family = ifa.ifa_addr.contents.sa_family
                if family == socket.AF_INET:
                    sa4 = ctypes.cast(ifa.ifa_addr, ctypes.POINTER(_SockAddrIn)).contents
                    ip: IPAddress = ipaddress.IPv4Address(bytes(sa4.sin_addr))
                    if not ip.is_unspecified:
                        addrs.append(ip)
                elif family == socket.AF_INET6:
                    sa6 = ctypes.cast(ifa.ifa_addr, ctypes.POINTER(_SockAddrIn6)).contents
                    ip6 = _unmap_ip(ipaddress.IPv6Address(bytes(sa6.sin6_addr)))
                    if not ip6.is_unspecified and not (
                        isinstance(ip6, ipaddress.IPv6Address) and ip6.is_link_local
                    ):
                        addrs.append(ip6)
            cur = ifa.ifa_next
    finally:
        if head:
            libc.freeifaddrs(head)
    return addrs


def _is_placeholder(value: str) -> bool:
    low = value.strip().lower()
    return low.startswith("replace-with-") or low in {"changeme", "change-me"}


def _parse_cidr(raw: str, name: str) -> IPNetwork | None:
    value = raw.strip()
    if not value:
        return None
    if "/" not in value:
        raise ValueError(f"Invalid {name} {raw!r}: expected CIDR notation (e.g. 172.31.0.0/24).")
    try:
        network = ipaddress.ip_network(value, strict=False)
    except ValueError as exc:
        raise ValueError(f"Invalid {name} {raw!r}: {exc}") from exc
    if network.prefixlen == 0:
        raise ValueError(f"{name} {raw!r} must not be a catch-all /0 prefix.")
    if network.network_address.is_unspecified:
        raise ValueError(f"{name} {raw!r} must not use an unspecified network address.")
    if isinstance(network, ipaddress.IPv6Network) and network.network_address.ipv4_mapped is not None:
        raise ValueError(f"{name} {raw!r} must not use an IPv4-mapped IPv6 prefix.")
    return network


@dataclass(frozen=True, slots=True)
class AdminConfig:
    """Validated configuration for the optional internal Admin API (:9090)."""

    bind_cidr: IPNetwork | None = None
    allow_cidr: IPNetwork | None = None
    token: str = field(default="", repr=False)
    port: int = DEFAULT_ADMIN_PORT
    inference_port: int = DEFAULT_PORT

    @property
    def enabled(self) -> bool:
        return self.bind_cidr is not None

    def __repr__(self) -> str:
        token_state = "[redacted]" if self.token else ""
        return (
            f"AdminConfig(enabled={self.enabled}, port={self.port}, "
            f"bind_cidr={self.bind_cidr!r}, allow_cidr={self.allow_cidr!r}, token={token_state!r})"
        )


def load_admin_config(
    environ: Mapping[str, str] | None = None,
    *,
    settings: Settings | None = None,
) -> AdminConfig:
    """Load and validate internal Admin API configuration from env or Settings."""
    if settings is not None and environ is None:
        inference_port = settings.port
        port = settings.admin_port
        raw_bind = settings.admin_bind_cidr
        raw_allow = settings.admin_allow_cidr
        token = settings.admin_api_token.strip()
    else:
        env = os.environ if environ is None else environ
        inference_port = settings.port if settings is not None else DEFAULT_PORT
        raw_pub = env.get("PORT", "").strip()
        if raw_pub:
            if not raw_pub.isascii() or not raw_pub.isdigit():
                raise ValueError(f"Invalid PORT {raw_pub!r}: must be an integer between 1 and 65535.")
            inference_port = int(raw_pub)

        port = DEFAULT_ADMIN_PORT
        raw_port = env.get("ADMIN_PORT", "").strip()
        if raw_port:
            if not raw_port.isascii() or not raw_port.isdigit():
                raise ValueError(f"Invalid ADMIN_PORT {raw_port!r}: must be an integer between 1 and 65535.")
            port = int(raw_port)
        raw_bind = env.get("ADMIN_BIND_CIDR", "")
        raw_allow = env.get("ADMIN_ALLOW_CIDR", "")
        token = env.get("ADMIN_API_TOKEN", "").strip()

    if port < 1 or port > 65535:
        raise ValueError(f"Invalid ADMIN_PORT {port}: must be between 1 and 65535.")
    if port == inference_port:
        raise ValueError(f"Invalid ADMIN_PORT {port}: must differ from inference port {inference_port}.")

    bind_cidr = _parse_cidr(raw_bind, "ADMIN_BIND_CIDR")
    allow_cidr = _parse_cidr(raw_allow, "ADMIN_ALLOW_CIDR")

    if token:
        if _is_placeholder(token):
            raise ValueError("ADMIN_API_TOKEN must not be a placeholder.")
        if not token.isascii() or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in token):
            raise ValueError("ADMIN_API_TOKEN must contain printable ASCII characters only.")
        if len(token.encode("ascii")) < MIN_ADMIN_TOKEN_LEN:
            raise ValueError(f"ADMIN_API_TOKEN must be at least {MIN_ADMIN_TOKEN_LEN} bytes.")

    if bind_cidr is not None:
        if allow_cidr is None:
            raise ValueError("ADMIN_ALLOW_CIDR is required when ADMIN_BIND_CIDR is set.")
        if not token and allow_cidr.num_addresses != 1:
            raise ValueError(
                "ADMIN_API_TOKEN is required unless ADMIN_ALLOW_CIDR is restricted to a single host (/32 or /128)."
            )

    return AdminConfig(
        bind_cidr=bind_cidr,
        allow_cidr=allow_cidr,
        token=token,
        port=port,
        inference_port=inference_port,
    )


def resolve_bind_addr(
    bind_cidr: IPNetwork | None,
    port: int,
    interface_ips: Sequence[IPAddress] | None = None,
    *,
    inference_port: int = DEFAULT_PORT,
) -> tuple[str, int]:
    """Resolve the exact bind IP inside ``ADMIN_BIND_CIDR`` (never ``0.0.0.0`` or ``::``)."""
    if port < 1 or port > 65535 or port == inference_port:
        raise ValueError(f"Invalid admin port {port}.")
    if bind_cidr is None:
        raise ValueError("ADMIN_BIND_CIDR is required to bind the internal Admin API.")

    addrs = list_interface_ips() if interface_ips is None else interface_ips
    for raw_addr in addrs:
        addr = _unmap_ip(raw_addr)
        if addr.is_unspecified:
            continue
        if addr in bind_cidr:
            return (str(addr), port)
    raise RuntimeError(f"No local interface IP found inside ADMIN_BIND_CIDR {bind_cidr}.")


def _parse_peer_ip(client: Any) -> IPAddress | None:
    if not isinstance(client, (tuple, list)) or not client:
        return None
    raw_host = client[0]
    if not isinstance(raw_host, str):
        return None
    host = raw_host.strip()
    if not host or "%" in host:
        return None
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return None
    return _unmap_ip(addr)


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"invalid JSON constant {token!r}")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key {key!r}")
        obj[key] = value
    return obj


class _AdminBodyError(ValueError):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


def _parse_strict_json_object(raw_body: bytes, context: str = "settings patch") -> dict[str, Any]:
    try:
        text = raw_body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _AdminBodyError(400, f"invalid UTF-8 in {context}") from exc
    if not text.strip():
        raise _AdminBodyError(400, f"invalid {context} JSON")
    try:
        parsed = json.loads(
            text,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except (ValueError, RecursionError) as exc:
        raise _AdminBodyError(400, f"invalid {context} JSON") from exc
    if not isinstance(parsed, dict):
        raise _AdminBodyError(400, f"{context} must be a JSON object")
    return parsed


async def _read_bounded_json_object(request: Request, max_bytes: int, context: str) -> dict[str, Any]:
    cl_values = request.headers.getlist("content-length")
    if len(cl_values) > 1:
        raise _AdminBodyError(400, "invalid Content-Length header")
    if len(cl_values) == 1:
        cl_str = cl_values[0].strip()
        if not cl_str.isascii() or not cl_str.isdigit():
            raise _AdminBodyError(400, "invalid Content-Length header")
        if int(cl_str) > max_bytes:
            raise _AdminBodyError(413, "request body too large")

    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(body) + len(chunk) > max_bytes:
                raise _AdminBodyError(413, "request body too large")
            body.extend(chunk)
    except ClientDisconnect as exc:
        raise _AdminBodyError(499, "request cancelled") from exc

    return _parse_strict_json_object(bytes(body), context=context)


def _error_response(
    status_code: int,
    message: str,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": message}, headers=headers)


async def _send_json_error(
    send: Any,
    method: str,
    status_code: int,
    message: str,
    extra_headers: list[tuple[bytes, bytes]] | None = None,
) -> None:
    body = json.dumps({"error": message}, separators=(",", ":")).encode("utf-8")
    headers: list[tuple[bytes, bytes]] = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
        (b"cache-control", b"no-store"),
        (b"x-content-type-options", b"nosniff"),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    await send({"type": "http.response.start", "status": status_code, "headers": headers})
    await send({"type": "http.response.body", "body": b"" if method == "HEAD" else body, "more_body": False})


class _AdminGuardMiddleware:
    """ASGI security guard enforcing peer IP CIDR allowlist, optional Bearer auth, and headers."""

    def __init__(self, app: Any, config: AdminConfig) -> None:
        self._app = app
        self._allow_cidr = config.allow_cidr
        self._token_bytes = config.token.encode("ascii") if config.token else b""

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        scope_type = scope.get("type")
        if scope_type == "lifespan":
            await self._app(scope, receive, send)
            return
        if scope_type != "http":
            if scope_type == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return

        method = str(scope.get("method", "GET")).upper()
        peer_ip = _parse_peer_ip(scope.get("client"))
        if peer_ip is None:
            await _send_json_error(send, method, 403, "invalid peer address")
            return

        if self._allow_cidr is None or peer_ip not in self._allow_cidr:
            await _send_json_error(send, method, 403, "peer outside allowed admin subnet")
            return

        if self._token_bytes:
            auth_headers = [val for name, val in scope.get("headers", ()) if name.lower() == b"authorization"]
            if len(auth_headers) != 1:
                await _send_json_error(
                    send,
                    method,
                    401,
                    "missing or invalid admin bearer token",
                    extra_headers=[(b"www-authenticate", b'Bearer realm="gpu-worker-admin"')],
                )
                return

            parts = auth_headers[0].split()
            if (
                len(parts) != 2
                or parts[0].lower() != b"bearer"
                or not hmac.compare_digest(parts[1], self._token_bytes)
            ):
                await _send_json_error(
                    send,
                    method,
                    401,
                    "missing or invalid admin bearer token",
                    extra_headers=[(b"www-authenticate", b'Bearer realm="gpu-worker-admin"')],
                )
                return

        async def send_with_security_headers(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                filtered = [
                    (k, v)
                    for k, v in message.get("headers", ())
                    if k.lower() not in (b"cache-control", b"x-content-type-options")
                ]
                filtered.append((b"cache-control", b"no-store"))
                filtered.append((b"x-content-type-options", b"nosniff"))
                message = {**message, "headers": filtered}
            await send(message)

        await self._app(scope, receive, send_with_security_headers)


def _non_negative_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float) and math.isfinite(value):
        return max(0, int(value))
    return 0


def _non_negative_float(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        fval = float(value)
        if math.isfinite(fval):
            return max(0.0, fval)
    return 0.0


def _sanitize_json_value(value: Any) -> Any:
    """Recursively replace non-finite floats with None so Starlette JSONResponse never raises."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {k: _sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_json_value(item) for item in value]
    if isinstance(value, tuple):
        return [_sanitize_json_value(item) for item in value]
    return value


def _build_admin_stats(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Enrich scheduler.status_snapshot() with standardized summary, progress, and metrics fields."""
    out: dict[str, Any] = _sanitize_json_value(snapshot)

    raw_device = snapshot.get("device")
    device = str(raw_device).strip() if isinstance(raw_device, str) and raw_device.strip() else "unknown"

    raw_loaded = snapshot.get("loaded_model")
    loaded_model = raw_loaded.strip() if isinstance(raw_loaded, str) and raw_loaded.strip() else None
    raw_loaded_device = snapshot.get("loaded_device")
    loaded_device = (
        raw_loaded_device.strip() if isinstance(raw_loaded_device, str) and raw_loaded_device.strip() else None
    )
    if loaded_model and loaded_device:
        loaded_model_val = f"{loaded_model} ({loaded_device})"
    elif loaded_model:
        loaded_model_val = loaded_model
    else:
        loaded_model_val = "none"

    raw_active = snapshot.get("active_job")
    active_job_short: str | None = None
    active_job_val = "idle"
    if isinstance(raw_active, Mapping):
        aj_model = str(raw_active.get("model") or "").strip()
        aj_op = str(raw_active.get("operation") or "").strip()
        aj_prio = str(raw_active.get("priority") or "").strip()
        if aj_model:
            active_job_short = f"{aj_model}/{aj_op}" if aj_op else aj_model
            meta_parts: list[str] = []
            if aj_prio:
                meta_parts.append(aj_prio)
            raw_elapsed = raw_active.get("elapsed_ms")
            if isinstance(raw_elapsed, (int, float)) and not isinstance(raw_elapsed, bool):
                elapsed_f = float(raw_elapsed)
                if math.isfinite(elapsed_f):
                    meta_parts.append(f"{max(0.0, elapsed_f):.0f}ms")
            active_job_val = f"{active_job_short} ({', '.join(meta_parts)})" if meta_parts else active_job_short

    raw_queue = snapshot.get("queue_depth")
    queue_map = raw_queue if isinstance(raw_queue, Mapping) else {}
    q_high = _non_negative_int(queue_map.get("high"))
    q_normal = _non_negative_int(queue_map.get("normal"))
    q_low = _non_negative_int(queue_map.get("low"))
    q_total = _non_negative_int(queue_map.get("total"))
    max_queue_size = _non_negative_int(snapshot.get("max_queue_size"))

    total_requests = _non_negative_int(snapshot.get("total_requests"))
    total_swaps = _non_negative_int(snapshot.get("total_swaps"))
    cooldown_sec = _non_negative_float(snapshot.get("cooldown_remaining_seconds"))

    if active_job_short:
        summary = f"device: {device} · active: {active_job_short} · queue: {q_total}/{max_queue_size}"
    else:
        summary = f"device: {device} · loaded: {loaded_model or 'none'} · queue: {q_total}/{max_queue_size}"

    progress: list[dict[str, Any]] = [
        {
            "label": "Queue Capacity",
            "current": q_total,
            "total": max_queue_size,
            "detail": f"high={q_high}, normal={q_normal}, low={q_low}",
        }
    ]

    metrics: list[dict[str, str]] = [
        {"label": "Device", "value": device},
        {"label": "Loaded Model", "value": loaded_model_val},
        {"label": "Active Job", "value": active_job_val},
        {"label": "Total Requests", "value": str(total_requests)},
        {"label": "Total Swaps", "value": str(total_swaps)},
        {"label": "Cooldown Remaining", "value": f"{cooldown_sec:.1f}s"},
    ]

    raw_models = snapshot.get("models")
    if isinstance(raw_models, Mapping):
        for model_id, raw_mstats in raw_models.items():
            mstats = raw_mstats if isinstance(raw_mstats, Mapping) else {}
            reqs = _non_negative_int(mstats.get("requests"))
            errs = _non_negative_int(mstats.get("errors"))
            avg_ms = _non_negative_float(mstats.get("avg_latency_ms"))
            if reqs > 0:
                if errs > 0:
                    val = f"{reqs} req ({errs} err) · {avg_ms:.1f} ms avg"
                else:
                    val = f"{reqs} req · {avg_ms:.1f} ms avg"
            elif errs > 0:
                val = f"0 req ({errs} err)"
            else:
                val = "0 req · —"
            metrics.append({"label": str(model_id), "value": val})

    out["summary"] = summary
    out["progress"] = progress
    out["metrics"] = metrics
    return out


def create_admin_app(
    *,
    scheduler: GpuScheduler,
    settings_store: RuntimeSettingsStore,
    config: AdminConfig,
) -> Any:
    """Build the isolated internal Admin API (:9090) ASGI application."""
    if not config.enabled:
        raise ValueError("Admin API cannot be created without a validated ADMIN_BIND_CIDR.")

    app = FastAPI(
        title="GPU Worker Internal Admin API",
        version=APP_VERSION,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        return _error_response(exc.status_code, str(exc.detail), headers=exc.headers)

    @app.exception_handler(Exception)
    async def handle_unexpected_exception(_request: Request, _exc: Exception) -> JSONResponse:
        _logger.exception("Unhandled exception in internal Admin API")
        return _error_response(500, "internal server error")

    @app.get("/admin/v1/manifest")
    async def get_manifest() -> dict[str, Any]:
        return {
            "service": "gpu-worker",
            "version": APP_VERSION,
            "capabilities": ["settings", "stats"],
            "endpoints": {
                "settings_get": "GET /admin/v1/settings",
                "settings_update": "PATCH /admin/v1/settings",
                "stats": "GET /admin/v1/stats",
            },
            "settings_schema": [dict(item) for item in SETTINGS_SCHEMA],
        }

    @app.get("/admin/v1/settings")
    async def get_settings() -> dict[str, int | str]:
        return settings_store.snapshot().to_flat_dict()

    @app.patch("/admin/v1/settings")
    async def patch_settings(request: Request) -> JSONResponse:
        try:
            parsed = await _read_bounded_json_object(request, MAX_ADMIN_BODY_BYTES, "settings patch")
            updated = settings_store.apply_patch(parsed)
        except _AdminBodyError as exc:
            return _error_response(exc.status_code, str(exc))
        except SettingsValidationError as exc:
            return _error_response(422, str(exc))
        return JSONResponse(status_code=200, content=updated.to_flat_dict())

    @app.get("/admin/v1/stats")
    async def get_stats() -> dict[str, Any]:
        return _build_admin_stats(scheduler.status_snapshot())

    return _AdminGuardMiddleware(app, config)
