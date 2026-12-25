"""Pydantic request/response schemas and bounds for the internal gpu-worker HTTP API."""

from __future__ import annotations

import math
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

PriorityLevel = Literal["critical", "high", "normal", "low"]

MAX_TEXT_EMBED_BATCH = 64
MAX_TEXT_EMBED_CHARS = 32_768

MAX_IMAGE_EMBED_BATCH = 32
MAX_IMAGE_TEXT_BATCH = 64
MAX_IMAGE_PIXELS = 25_000_000  # 25 MP per-image pixel-bomb guard
MAX_IMAGE_BATCH_PIXELS = 40_000_000  # 40 MP cumulative batch pixel cap (~120 MB RGB RAM)
MAX_IMAGE_BODY_BYTES = 16 << 20  # 16 MiB

MAX_AUDIO_EMBED_BATCH = 16
MAX_AUDIO_TEXT_BATCH = 64
MAX_AUDIO_BODY_BYTES = 32 << 20  # 32 MiB
CLAP_SAMPLE_RATE = 48_000
MAX_AUDIO_DURATION_SECONDS = 60

MAX_CLASSIFY_BATCH = 64
MAX_CLASSIFY_TEXT_CHARS = 16_000
MIN_CLASSIFY_LABELS = 2
MAX_CLASSIFY_LABELS = 16
MAX_CLASSIFY_LABEL_CHARS = 64
MAX_CLASSIFY_DESC_CHARS = 160
MAX_CLASSIFY_TASK_CHARS = 64
MAX_CLASSIFY_PROMPT_CHARS = 320

MAX_CHAT_SYSTEM_CHARS = 8_192
MAX_CHAT_USER_CHARS = 16_384
MIN_CHAT_MAX_TOKENS = 1
MAX_CHAT_MAX_TOKENS = 512
MIN_CHAT_TEMPERATURE = 0.0
MAX_CHAT_TEMPERATURE = 2.0
MIN_CHAT_TIMEOUT_SECONDS = 1.0
MAX_CHAT_TIMEOUT_SECONDS = 60.0

MAX_TEXT_BODY_BYTES = 2 << 20  # 2 MiB
MAX_CLASSIFY_BODY_BYTES = 2 << 20  # 2 MiB
MAX_CHAT_BODY_BYTES = 256 << 10  # 256 KiB


class EmbedTextRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    texts: Annotated[list[str], Field(min_length=1, max_length=MAX_TEXT_EMBED_BATCH)]
    model: str = "bge-m3"
    priority: PriorityLevel = "normal"

    @model_validator(mode="after")
    def validate_texts(self) -> EmbedTextRequest:
        for idx, text in enumerate(self.texts):
            if len(text) > MAX_TEXT_EMBED_CHARS:
                raise ValueError(f"texts[{idx}] exceeds {MAX_TEXT_EMBED_CHARS} characters.")
        return self


class EmbedImageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    texts: Annotated[list[str], Field(min_length=1, max_length=MAX_IMAGE_TEXT_BATCH)] | None = None
    images_b64: Annotated[list[str], Field(min_length=1, max_length=MAX_IMAGE_EMBED_BATCH)] | None = None
    model: str = "siglip2"
    priority: PriorityLevel = "normal"

    @model_validator(mode="after")
    def validate_choice(self) -> EmbedImageRequest:
        if (self.texts is None) == (self.images_b64 is None):
            raise ValueError("Specify exactly one of 'texts' or 'images_b64'.")
        if self.texts is not None:
            for idx, text in enumerate(self.texts):
                if len(text) > 4_096:
                    raise ValueError(f"texts[{idx}] exceeds 4096 characters.")
        if self.images_b64 is not None:
            for idx, item in enumerate(self.images_b64):
                if not item or not item.strip():
                    raise ValueError(f"images_b64[{idx}] must not be blank.")
        return self


class EmbedAudioRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    texts: Annotated[list[str], Field(min_length=1, max_length=MAX_AUDIO_TEXT_BATCH)] | None = None
    waveforms_f32_b64: Annotated[list[str], Field(min_length=1, max_length=MAX_AUDIO_EMBED_BATCH)] | None = None
    sample_rate: Literal[48_000] = CLAP_SAMPLE_RATE
    model: str = "clap"
    priority: PriorityLevel = "normal"

    @model_validator(mode="after")
    def validate_choice(self) -> EmbedAudioRequest:
        if (self.texts is None) == (self.waveforms_f32_b64 is None):
            raise ValueError("Specify exactly one of 'texts' or 'waveforms_f32_b64'.")
        if self.texts is not None:
            for idx, text in enumerate(self.texts):
                if len(text) > 4_096:
                    raise ValueError(f"texts[{idx}] exceeds 4096 characters.")
        if self.waveforms_f32_b64 is not None:
            for idx, item in enumerate(self.waveforms_f32_b64):
                if not item or not item.strip():
                    raise ValueError(f"waveforms_f32_b64[{idx}] must not be blank.")
        return self


class EmbedResponse(BaseModel):
    model: str
    dim: int
    vectors: list[list[float]]


LabelName = Annotated[str, Field(min_length=1, max_length=MAX_CLASSIFY_LABEL_CHARS)]
LabelDescription = Annotated[str, Field(min_length=1, max_length=MAX_CLASSIFY_DESC_CHARS)]


class ClassifyItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=MAX_CLASSIFY_TEXT_CHARS)
    labels: list[LabelName] | dict[LabelName, LabelDescription | None] = Field(
        min_length=MIN_CLASSIFY_LABELS,
        max_length=MAX_CLASSIFY_LABELS,
    )
    task: str = Field(default="decision", min_length=1, max_length=MAX_CLASSIFY_TASK_CHARS)
    prompt: str | None = Field(default=None, min_length=1, max_length=MAX_CLASSIFY_PROMPT_CHARS)
    multi_label: bool = False

    @model_validator(mode="after")
    def validate_item(self) -> ClassifyItem:
        if not self.text.strip():
            raise ValueError("text must not be blank.")
        if not self.task.strip():
            raise ValueError("task must not be blank.")
        if self.prompt is not None and not self.prompt.strip():
            raise ValueError("prompt must not be blank when provided.")
        if isinstance(self.labels, list):
            if any(not name.strip() for name in self.labels):
                raise ValueError("Label names must not be blank.")
            if len(set(self.labels)) != len(self.labels):
                raise ValueError("Label names must be unique.")
        else:
            for name, desc in self.labels.items():
                if not name.strip():
                    raise ValueError("Label names must not be blank.")
                if desc is not None and not desc.strip():
                    raise ValueError("Label descriptions must not be blank when provided.")
        return self


class ClassifyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str = "amber-150m"
    items: Annotated[list[ClassifyItem], Field(min_length=1, max_length=MAX_CLASSIFY_BATCH)]
    priority: PriorityLevel = "high"


class PredictionScore(BaseModel):
    label: str
    score: float


class ClassifyItemResult(BaseModel):
    index: int
    prediction: str
    score: float
    probabilities: dict[str, float]
    predictions: list[PredictionScore]
    prompt_tokens: int


class ClassifyUsage(BaseModel):
    prompt_tokens: int
    total_tokens: int


class ClassifyResponse(BaseModel):
    model: str
    results: list[ClassifyItemResult]
    usage: ClassifyUsage


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str = "qwen2.5-1.5b"
    system: str = Field(default="", max_length=MAX_CHAT_SYSTEM_CHARS)
    user: str = Field(min_length=1, max_length=MAX_CHAT_USER_CHARS)
    max_tokens: int = Field(default=160, ge=MIN_CHAT_MAX_TOKENS, le=MAX_CHAT_MAX_TOKENS)
    temperature: float = Field(default=0.1, ge=MIN_CHAT_TEMPERATURE, le=MAX_CHAT_TEMPERATURE)
    timeout_seconds: float = Field(default=60.0, ge=MIN_CHAT_TIMEOUT_SECONDS, le=MAX_CHAT_TIMEOUT_SECONDS)
    priority: PriorityLevel = "normal"

    @model_validator(mode="after")
    def validate_chat(self) -> ChatRequest:
        if "\x00" in self.system or "\x00" in self.user:
            raise ValueError("system and user messages must not contain NUL bytes.")
        if not self.user.strip():
            raise ValueError("user message must not be blank.")
        if not math.isfinite(self.temperature):
            raise ValueError("temperature must be a finite number.")
        if not math.isfinite(self.timeout_seconds):
            raise ValueError("timeout_seconds must be a finite number.")
        return self


class ChatResponse(BaseModel):
    model: str
    content: str


class ModelInfo(BaseModel):
    id: str
    aliases: list[str]
    capabilities: list[str]
    dim: int | None = None
    loaded: bool
    loaded_device: str | None = None


class ModelsResponse(BaseModel):
    models: list[ModelInfo]


class ErrorDetail(BaseModel):
    message: str
    type: str
    code: str


class ErrorEnvelope(BaseModel):
    error: ErrorDetail


def make_error_payload(message: str, error_type: str, code: str) -> dict[str, Any]:
    return {
        "error": {
            "message": message,
            "type": error_type,
            "code": code,
        }
    }
