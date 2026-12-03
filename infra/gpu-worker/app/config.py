"""Configuration and thread-safe mutable runtime settings for gpu-worker."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import json
import logging
import math
import os
from pathlib import Path
import tempfile
from threading import Lock
from typing import Any

_logger = logging.getLogger(__name__)

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8080
DEFAULT_ADMIN_PORT = 9090
DEFAULT_MODELS_DIR = "/data/models"
DEFAULT_LLAMA_DIR = "/opt/llama"

DEFAULT_HIGH_COOLDOWN_SECONDS = 8
MIN_HIGH_COOLDOWN_SECONDS = 0
MAX_HIGH_COOLDOWN_SECONDS = 60

DEFAULT_IDLE_TIMEOUT_SECONDS = 180
MIN_IDLE_TIMEOUT_SECONDS = 0
MAX_IDLE_TIMEOUT_SECONDS = 3600

DEFAULT_MAX_QUEUE_SIZE = 64
MIN_MAX_QUEUE_SIZE = 8
MAX_MAX_QUEUE_SIZE = 256

DEFAULT_REQUEST_TIMEOUT_SECONDS = 60.0
MIN_REQUEST_TIMEOUT_SECONDS = 1.0
MAX_REQUEST_TIMEOUT_SECONDS = 300.0

ALLOWED_DEVICES: tuple[str, ...] = ("cuda", "cpu")
ALLOWED_PRECISIONS: tuple[str, ...] = ("fp16", "fp32")

DEFAULT_LLAMA_MODEL_URL = (
    "https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/main/"
    "qwen2.5-1.5b-instruct-q4_k_m.gguf"
)
DEFAULT_LLAMA_MODEL_FILENAME = "qwen2.5-1.5b-instruct-q4_k_m.gguf"
DEFAULT_LLAMA_THREADS = 4
DEFAULT_LLAMA_GPU_LAYERS = 99

SETTINGS_SCHEMA: tuple[dict[str, Any], ...] = (
    {
        "key": "high_cooldown_seconds",
        "label": "High-priority cooldown (seconds)",
        "type": "int",
        "min": MIN_HIGH_COOLDOWN_SECONDS,
        "max": MAX_HIGH_COOLDOWN_SECONDS,
        "help": (
            "Seconds to keep a model resident after a high-priority job completes before "
            "swapping to a low-priority job for a different model (0–60)."
        ),
    },
    {
        "key": "idle_timeout_seconds",
        "label": "Idle VRAM unload timeout (seconds)",
        "type": "int",
        "min": MIN_IDLE_TIMEOUT_SECONDS,
        "max": MAX_IDLE_TIMEOUT_SECONDS,
        "help": (
            "Seconds of inactivity before automatically unloading the resident model from VRAM. "
            "Set to 0 to keep resident permanently (0–3,600)."
        ),
    },
    {
        "key": "device",
        "label": "Compute device",
        "type": "enum",
        "options": list(ALLOWED_DEVICES),
        "help": "Target compute device for inference models ('cuda' or 'cpu').",
    },
    {
        "key": "max_queue_size",
        "label": "Max queue depth",
        "type": "int",
        "min": MIN_MAX_QUEUE_SIZE,
        "max": MAX_MAX_QUEUE_SIZE,
        "help": "Maximum queued inference jobs before rejecting new requests with HTTP 429 (8–256).",
    },
)

ALLOWED_SETTING_KEYS: frozenset[str] = frozenset(item["key"] for item in SETTINGS_SCHEMA)

_INT_BOUNDS: dict[str, tuple[int, int]] = {
    "high_cooldown_seconds": (MIN_HIGH_COOLDOWN_SECONDS, MAX_HIGH_COOLDOWN_SECONDS),
    "idle_timeout_seconds": (MIN_IDLE_TIMEOUT_SECONDS, MAX_IDLE_TIMEOUT_SECONDS),
    "max_queue_size": (MIN_MAX_QUEUE_SIZE, MAX_MAX_QUEUE_SIZE),
}


class SettingsValidationError(ValueError):
    """Raised when runtime settings or an Admin API patch fails strict validation."""


def _parse_int_env(env: Mapping[str, str], name: str, default: int, *, low: int, high: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid {name}={raw!r}: must be an integer.") from exc
    if val < low or val > high:
        raise ValueError(f"Invalid {name}={val}: must be between {low} and {high}.")
    return val


def _parse_float_env(env: Mapping[str, str], name: str, default: float, *, low: float, high: float) -> float:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid {name}={raw!r}: must be a number.") from exc
    if not math.isfinite(val) or val < low or val > high:
        raise ValueError(f"Invalid {name}={val}: must be finite and between {low} and {high}.")
    return val


def validate_runtime_patch(parsed: Mapping[str, Any]) -> dict[str, int | str]:
    """Strictly validate a runtime settings patch dictionary."""
    if not parsed:
        raise SettingsValidationError("settings patch must contain at least one field")

    unknown = sorted(set(parsed.keys()) - ALLOWED_SETTING_KEYS)
    if unknown:
        raise SettingsValidationError(f"unknown field {unknown[0]!r}")

    validated: dict[str, int | str] = {}
    for key, (low, high) in _INT_BOUNDS.items():
        if key in parsed:
            val = parsed[key]
            if isinstance(val, bool) or not isinstance(val, int):
                raise SettingsValidationError(f"{key} must be an integer")
            if not (low <= val <= high):
                raise SettingsValidationError(f"{key} must be between {low} and {high}")
            validated[key] = val

    if "device" in parsed:
        val = parsed["device"]
        if not isinstance(val, str) or val not in ALLOWED_DEVICES:
            raise SettingsValidationError("device must be 'cuda' or 'cpu'")
        validated["device"] = val

    return validated


@dataclass(frozen=True, slots=True)
class RuntimeSettings:
    """Point-in-time snapshot of mutable runtime settings."""

    high_cooldown_seconds: int = DEFAULT_HIGH_COOLDOWN_SECONDS
    idle_timeout_seconds: int = DEFAULT_IDLE_TIMEOUT_SECONDS
    device: str = "cuda"
    max_queue_size: int = DEFAULT_MAX_QUEUE_SIZE

    def to_flat_dict(self) -> dict[str, int | str]:
        return {
            "high_cooldown_seconds": int(self.high_cooldown_seconds),
            "idle_timeout_seconds": int(self.idle_timeout_seconds),
            "device": str(self.device),
            "max_queue_size": int(self.max_queue_size),
        }


class RuntimeSettingsStore:
    """Thread-safe mutable runtime settings with optional atomic JSON file persistence."""

    def __init__(
        self,
        initial: RuntimeSettings | None = None,
        *,
        persist_path: Path | None = None,
        on_change: Callable[[RuntimeSettings], None] | None = None,
    ) -> None:
        base = initial or RuntimeSettings()
        validate_runtime_patch(base.to_flat_dict())
        self._lock = Lock()
        self._settings = base
        self._persist_path = persist_path
        self._listeners: list[Callable[[RuntimeSettings], None]] = []
        if on_change is not None:
            self._listeners.append(on_change)
        if persist_path is not None:
            self._load_persisted(persist_path)

    def _load_persisted(self, path: Path) -> None:
        if not path.is_file():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                _logger.warning("Ignoring non-object persisted settings at %s", path)
                return
            known = {k: v for k, v in raw.items() if k in ALLOWED_SETTING_KEYS}
            if not known:
                return
            validated = validate_runtime_patch(known)
        except Exception as exc:
            _logger.warning("Ignoring invalid persisted settings at %s: %s", path, exc)
            return

        with self._lock:
            cur = self._settings
            self._settings = RuntimeSettings(
                high_cooldown_seconds=int(validated.get("high_cooldown_seconds", cur.high_cooldown_seconds)),
                idle_timeout_seconds=int(validated.get("idle_timeout_seconds", cur.idle_timeout_seconds)),
                device=str(validated.get("device", cur.device)),
                max_queue_size=int(validated.get("max_queue_size", cur.max_queue_size)),
            )

    def add_listener(self, callback: Callable[[RuntimeSettings], None]) -> None:
        with self._lock:
            self._listeners.append(callback)

    def snapshot(self) -> RuntimeSettings:
        with self._lock:
            return self._settings

    def _atomic_persist(self, path: Path, payload: dict[str, int | str]) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            data = json.dumps(payload, indent=2, sort_keys=True) + "\n"
            fd, tmp_name = tempfile.mkstemp(prefix=".runtime_settings.", suffix=".tmp", dir=str(path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp_name, path)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        except OSError as exc:
            _logger.warning("Failed to persist runtime settings to %s (keeping in-memory): %s", path, exc)

    def apply_patch(self, patch: Mapping[str, Any]) -> RuntimeSettings:
        validated = validate_runtime_patch(patch)
        with self._lock:
            cur = self._settings
            updated = RuntimeSettings(
                high_cooldown_seconds=int(validated.get("high_cooldown_seconds", cur.high_cooldown_seconds)),
                idle_timeout_seconds=int(validated.get("idle_timeout_seconds", cur.idle_timeout_seconds)),
                device=str(validated.get("device", cur.device)),
                max_queue_size=int(validated.get("max_queue_size", cur.max_queue_size)),
            )
            self._settings = updated
            if self._persist_path is not None:
                self._atomic_persist(self._persist_path, updated.to_flat_dict())
            listeners = list(self._listeners)

        for cb in listeners:
            try:
                cb(updated)
            except Exception:
                _logger.exception("Error inside RuntimeSettingsStore change listener")
        return updated


@dataclass(frozen=True, slots=True)
class Settings:
    """Static startup configuration loaded from environment variables."""

    host: str = DEFAULT_HOST
    bind_cidr: str = ""
    port: int = DEFAULT_PORT
    models_dir: Path = Path(DEFAULT_MODELS_DIR)
    device: str = "cuda"
    precision: str | None = None
    high_cooldown_seconds: int = DEFAULT_HIGH_COOLDOWN_SECONDS
    idle_timeout_seconds: int = DEFAULT_IDLE_TIMEOUT_SECONDS
    max_queue_size: int = DEFAULT_MAX_QUEUE_SIZE
    default_request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS
    bge_m3_revision: str | None = None
    siglip2_revision: str | None = None
    clap_revision: str | None = None
    llama_dir: Path = Path(DEFAULT_LLAMA_DIR)
    llama_gpu_layers: int = DEFAULT_LLAMA_GPU_LAYERS
    llama_threads: int = DEFAULT_LLAMA_THREADS
    llama_model_url: str = DEFAULT_LLAMA_MODEL_URL
    llama_model_filename: str = DEFAULT_LLAMA_MODEL_FILENAME
    llama_model_sha256: str = ""
    runtime_settings_path: Path | None = Path(DEFAULT_MODELS_DIR) / "runtime_settings.json"
    admin_port: int = DEFAULT_ADMIN_PORT
    admin_bind_cidr: str = ""
    admin_allow_cidr: str = ""
    admin_api_token: str = field(default="", repr=False)

    def initial_runtime_settings(self) -> RuntimeSettings:
        return RuntimeSettings(
            high_cooldown_seconds=self.high_cooldown_seconds,
            idle_timeout_seconds=self.idle_timeout_seconds,
            device=self.device,
            max_queue_size=self.max_queue_size,
        )

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if environ is None else environ
        host = env.get("HOST", DEFAULT_HOST).strip() or DEFAULT_HOST
        bind_cidr = env.get("BIND_CIDR", "").strip()
        port = _parse_int_env(env, "PORT", DEFAULT_PORT, low=1, high=65535)
        admin_port = _parse_int_env(env, "ADMIN_PORT", DEFAULT_ADMIN_PORT, low=1, high=65535)
        models_dir = Path(env.get("MODELS_DIR", DEFAULT_MODELS_DIR).strip() or DEFAULT_MODELS_DIR)

        device = (env.get("DEVICE", "cuda").strip().lower()) or "cuda"
        if device not in ALLOWED_DEVICES:
            raise ValueError(f"Invalid DEVICE={device!r}: expected 'cuda' or 'cpu'.")

        raw_precision = env.get("PRECISION", "").strip().lower()
        precision: str | None = None
        if raw_precision:
            if raw_precision not in ALLOWED_PRECISIONS:
                raise ValueError(f"Invalid PRECISION={raw_precision!r}: expected 'fp16' or 'fp32'.")
            precision = raw_precision

        high_cooldown_seconds = _parse_int_env(
            env,
            "HIGH_COOLDOWN_SECONDS",
            DEFAULT_HIGH_COOLDOWN_SECONDS,
            low=MIN_HIGH_COOLDOWN_SECONDS,
            high=MAX_HIGH_COOLDOWN_SECONDS,
        )
        idle_timeout_seconds = _parse_int_env(
            env,
            "IDLE_TIMEOUT_SECONDS",
            DEFAULT_IDLE_TIMEOUT_SECONDS,
            low=MIN_IDLE_TIMEOUT_SECONDS,
            high=MAX_IDLE_TIMEOUT_SECONDS,
        )
        max_queue_size = _parse_int_env(
            env,
            "MAX_QUEUE_SIZE",
            DEFAULT_MAX_QUEUE_SIZE,
            low=MIN_MAX_QUEUE_SIZE,
            high=MAX_MAX_QUEUE_SIZE,
        )
        default_request_timeout_seconds = _parse_float_env(
            env,
            "DEFAULT_REQUEST_TIMEOUT_SECONDS",
            DEFAULT_REQUEST_TIMEOUT_SECONDS,
            low=MIN_REQUEST_TIMEOUT_SECONDS,
            high=MAX_REQUEST_TIMEOUT_SECONDS,
        )

        bge_m3_revision = env.get("BGE_M3_REVISION", "").strip() or None
        siglip2_revision = env.get("SIGLIP2_REVISION", "").strip() or None
        clap_revision = env.get("CLAP_REVISION", "").strip() or None

        llama_dir = Path(env.get("LLAMA_DIR", DEFAULT_LLAMA_DIR).strip() or DEFAULT_LLAMA_DIR)
        llama_gpu_layers = _parse_int_env(env, "LLAMA_GPU_LAYERS", DEFAULT_LLAMA_GPU_LAYERS, low=0, high=999)
        llama_threads = _parse_int_env(env, "LLAMA_THREADS", DEFAULT_LLAMA_THREADS, low=1, high=64)
        llama_model_url = env.get("LLAMA_MODEL_URL", DEFAULT_LLAMA_MODEL_URL).strip() or DEFAULT_LLAMA_MODEL_URL
        llama_model_filename = (
            env.get("LLAMA_MODEL_FILENAME", DEFAULT_LLAMA_MODEL_FILENAME).strip() or DEFAULT_LLAMA_MODEL_FILENAME
        )
        if "/" in llama_model_filename or "\\" in llama_model_filename or llama_model_filename in (".", ".."):
            raise ValueError(f"Invalid LLAMA_MODEL_FILENAME={llama_model_filename!r}.")
        llama_model_sha256 = env.get("LLAMA_MODEL_SHA256", "").strip().lower()
        if llama_model_sha256 and (len(llama_model_sha256) != 64 or any(c not in "0123456789abcdef" for c in llama_model_sha256)):
            raise ValueError("Invalid LLAMA_MODEL_SHA256: expected 64-character lowercase hex digest.")

        if "RUNTIME_SETTINGS_PATH" in env:
            raw_persist = env["RUNTIME_SETTINGS_PATH"].strip()
            runtime_settings_path: Path | None = Path(raw_persist) if raw_persist else None
        else:
            runtime_settings_path = models_dir / "runtime_settings.json"

        return cls(
            host=host,
            bind_cidr=bind_cidr,
            port=port,
            models_dir=models_dir,
            device=device,
            precision=precision,
            high_cooldown_seconds=high_cooldown_seconds,
            idle_timeout_seconds=idle_timeout_seconds,
            max_queue_size=max_queue_size,
            default_request_timeout_seconds=default_request_timeout_seconds,
            bge_m3_revision=bge_m3_revision,
            siglip2_revision=siglip2_revision,
            clap_revision=clap_revision,
            llama_dir=llama_dir,
            llama_gpu_layers=llama_gpu_layers,
            llama_threads=llama_threads,
            llama_model_url=llama_model_url,
            llama_model_filename=llama_model_filename,
            llama_model_sha256=llama_model_sha256,
            runtime_settings_path=runtime_settings_path,
            admin_port=admin_port,
            admin_bind_cidr=env.get("ADMIN_BIND_CIDR", "").strip(),
            admin_allow_cidr=env.get("ADMIN_ALLOW_CIDR", "").strip(),
            admin_api_token=env.get("ADMIN_API_TOKEN", "").strip(),
        )
