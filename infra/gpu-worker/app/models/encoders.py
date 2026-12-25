"""Multimodal embedding encoders (bge-m3, siglip2, clap) with transformers v4/v5 compatibility."""

from __future__ import annotations

from collections.abc import Sequence
import logging
import os
from pathlib import Path
import threading
from typing import Any

# Prevent transformers from querying Hugging Face PR discussions during local-cache loads.
os.environ.setdefault("DISABLE_SAFETENSORS_CONVERSION", "1")

import numpy as np

from app.models.base import (
    JobCancelledError,
    l2_normalize_batch,
    release_torch_cuda_cache,
    resolve_torch_device_and_dtype,
)

_logger = logging.getLogger(__name__)

TEXT_EMBEDDING_DIM = 1024
VISUAL_EMBEDDING_DIM = 768
AUDIO_EMBEDDING_DIM = 512

# Micro-batch caps on 3 GiB CUDA VRAM so large requests never trigger CUDA OOM.
CUDA_TEXT_MICRO_BATCH = 8
CUDA_QUERY_TEXT_MICRO_BATCH = 16
SHORT_QUERY_MAX_CHARS = 512
CUDA_VISUAL_MICRO_BATCH = 8
CUDA_AUDIO_MICRO_BATCH = 4


def _as_feature_tensor(output: Any) -> Any:
    """Extract raw feature tensor across both transformers v4 (Tensor) and v5 (BaseModelOutputWithPooling)."""
    if hasattr(output, "pooler_output") and output.pooler_output is not None:
        return output.pooler_output
    if hasattr(output, "image_embeds") and output.image_embeds is not None:
        return output.image_embeds
    if hasattr(output, "text_embeds") and output.text_embeds is not None:
        return output.text_embeds
    if hasattr(output, "audio_embeds") and output.audio_embeds is not None:
        return output.audio_embeds
    if hasattr(output, "last_hidden_state") and output.last_hidden_state is not None:
        return output.last_hidden_state[:, 0]
    return output


def _from_pretrained_local_first(loader_cls: Any, repo_id: str, **kwargs: Any) -> Any:
    """Load from local HF cache without network I/O, falling back to Hub on cache miss."""
    try:
        return loader_cls.from_pretrained(repo_id, local_files_only=True, **kwargs)
    except (OSError, ValueError) as exc:
        _logger.info("Local HF cache miss for %s (%s); falling back to online download", repo_id, exc)
        return loader_cls.from_pretrained(repo_id, **kwargs)


def _from_pretrained_with_dtype(
    model_cls: Any,
    repo_id: str,
    *,
    cache_dir: str | None,
    dtype: Any,
    revision: str | None = None,
    use_safetensors: bool | None = None,
) -> Any:
    """Load a transformers model using v5 ``dtype=`` with transparent fallback to v4 ``torch_dtype=``."""
    extra: dict[str, Any] = {"cache_dir": cache_dir}
    if revision:
        extra["revision"] = revision
    if use_safetensors is not None:
        extra["use_safetensors"] = use_safetensors
    try:
        return _from_pretrained_local_first(model_cls, repo_id, dtype=dtype, **extra)
    except TypeError:
        return _from_pretrained_local_first(model_cls, repo_id, torch_dtype=dtype, **extra)


class BgeM3Encoder:
    """Lazy-loading multilingual dense text encoder (BAAI/bge-m3, 1024d)."""

    model_id: str = "bge-m3"
    aliases: tuple[str, ...] = ("BAAI/bge-m3",)
    capabilities: tuple[str, ...] = ("embed_text",)
    co_resident_ops: tuple[str, ...] = ("embed_text",)
    dim: int = TEXT_EMBEDDING_DIM
    is_subprocess: bool = False

    def __init__(
        self,
        repo_id: str = "BAAI/bge-m3",
        *,
        cache_dir: Path | None = None,
        max_length: int = 1024,
        precision: str | None = None,
        revision: str | None = None,
    ) -> None:
        self.repo_id = repo_id
        self._cache_dir = str(cache_dir) if cache_dir else None
        self._max_length = max_length
        self._precision = precision
        self._revision = revision
        self._tokenizer: Any = None
        self._model: Any = None
        self._device: str | None = None
        self._requested_device: str | None = None
        self._op_lock = threading.RLock()

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    @property
    def loaded_device(self) -> str | None:
        return self._device

    @property
    def requested_device(self) -> str | None:
        return self._requested_device

    @property
    def load_mode(self) -> str | None:
        return "text" if self._model is not None else None

    def load_text_only(self, device: str) -> None:
        self.load(device)

    def load(self, device: str) -> None:
        with self._op_lock:
            if self._model is not None and self._requested_device == device:
                return
            if self._model is not None:
                self.unload()

            from transformers import AutoModel, AutoTokenizer

            torch_device, dtype = resolve_torch_device_and_dtype(device, self._precision)
            _logger.info("Loading %s (%s) on %s (dtype=%s)", self.model_id, self.repo_id, torch_device, dtype)
            tokenizer: Any = None
            model: Any = None
            try:
                tok_kwargs: dict[str, Any] = {"cache_dir": self._cache_dir}
                if self._revision:
                    tok_kwargs["revision"] = self._revision
                tokenizer = _from_pretrained_local_first(AutoTokenizer, self.repo_id, **tok_kwargs)
                model = _from_pretrained_with_dtype(
                    AutoModel, self.repo_id, cache_dir=self._cache_dir, dtype=dtype, revision=self._revision
                )
                model.to(torch_device)
                model.eval()
            except BaseException:
                del model
                del tokenizer
                release_torch_cuda_cache()
                raise
            self._tokenizer = tokenizer
            self._model = model
            self._device = str(torch_device)
            self._requested_device = device

    def unload(self) -> None:
        with self._op_lock:
            if self._model is None and self._tokenizer is None:
                return
            _logger.info("Unloading %s from %s", self.model_id, self._device)
            self._model = None
            self._tokenizer = None
            self._device = None
            self._requested_device = None
            release_torch_cuda_cache()

    def encode_texts(self, texts: Sequence[str], *, cancel_event: threading.Event | None = None) -> list[list[float]]:
        if not texts:
            return []
        with self._op_lock:
            if self._model is None or self._tokenizer is None:
                raise RuntimeError("bge-m3 encoder is not loaded; call load(device) first.")
            import torch

            device = next(self._model.parameters()).device
            all_short = all(len(t) <= SHORT_QUERY_MAX_CHARS for t in texts)
            cuda_batch = CUDA_QUERY_TEXT_MICRO_BATCH if all_short else CUDA_TEXT_MICRO_BATCH
            chunk_size = cuda_batch if device.type == "cuda" else len(texts)
            results: list[list[float]] = []
            for start in range(0, len(texts), chunk_size):
                if cancel_event is not None and cancel_event.is_set():
                    raise JobCancelledError("bge-m3 encoding cancelled.")
                batch = list(texts[start : start + chunk_size])
                encoded = self._tokenizer(
                    batch,
                    padding=True,
                    truncation=True,
                    max_length=self._max_length,
                    return_tensors="pt",
                )
                encoded = {k: v.to(device) for k, v in encoded.items()}
                with torch.inference_mode():
                    outputs = self._model(**encoded)
                    cls_vec = outputs.last_hidden_state[:, 0].float()
                    cls_vec = torch.nn.functional.normalize(cls_vec, p=2, dim=-1)
                    vectors = cls_vec.cpu().tolist()
                results.extend(l2_normalize_batch(vectors, self.dim))
            return results

    def run(
        self,
        operation: str,
        payload: dict[str, Any],
        *,
        device: str,
        cancel_event: threading.Event,
    ) -> dict[str, Any]:
        del device
        if operation != "embed_text":
            raise ValueError(f"Unsupported operation {operation!r} for {self.model_id}.")
        vectors = self.encode_texts(payload["texts"], cancel_event=cancel_event)
        return {"model": self.model_id, "dim": self.dim, "vectors": vectors}


class Siglip2Encoder:
    """Lazy-loading multimodal vision-text encoder (google/siglip2-base-patch16-224, 768d)."""

    model_id: str = "siglip2"
    aliases: tuple[str, ...] = ("google/siglip2-base-patch16-224",)
    capabilities: tuple[str, ...] = ("embed_image", "embed_image_text")
    co_resident_ops: tuple[str, ...] = ("embed_image_text",)
    dim: int = VISUAL_EMBEDDING_DIM
    is_subprocess: bool = False

    def __init__(
        self,
        repo_id: str = "google/siglip2-base-patch16-224",
        *,
        cache_dir: Path | None = None,
        precision: str | None = None,
        revision: str | None = None,
    ) -> None:
        self.repo_id = repo_id
        self._cache_dir = str(cache_dir) if cache_dir else None
        self._precision = precision
        self._revision = revision
        self._processor: Any = None
        self._model: Any = None
        self._load_mode: str | None = None
        self._device: str | None = None
        self._requested_device: str | None = None
        self._op_lock = threading.RLock()

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    @property
    def load_mode(self) -> str | None:
        return self._load_mode

    @property
    def loaded_device(self) -> str | None:
        return self._device

    @property
    def requested_device(self) -> str | None:
        return self._requested_device

    def load_text_only(self, device: str) -> None:
        with self._op_lock:
            if self._model is not None and self._load_mode == "text" and self._requested_device == device:
                return
            if self.is_loaded:
                self.unload()

            from transformers import AutoModel, AutoProcessor

            torch_device, dtype = resolve_torch_device_and_dtype(device, self._precision)
            _logger.info("Loading %s text-only (%s) on %s (dtype=%s)", self.model_id, self.repo_id, torch_device, dtype)
            processor: Any = None
            model: Any = None
            try:
                proc_kwargs: dict[str, Any] = {"cache_dir": self._cache_dir}
                if self._revision:
                    proc_kwargs["revision"] = self._revision
                processor = _from_pretrained_local_first(AutoProcessor, self.repo_id, **proc_kwargs)
                model = _from_pretrained_with_dtype(
                    AutoModel,
                    self.repo_id,
                    cache_dir=self._cache_dir,
                    dtype=dtype,
                    revision=self._revision,
                    use_safetensors=True,
                )
                # Drop vision tower weights on CPU before moving text tower to VRAM.
                if hasattr(model, "vision_model"):
                    del model.vision_model
                model.to(torch_device)
                model.eval()
            except BaseException:
                del model
                del processor
                release_torch_cuda_cache()
                raise
            self._processor = processor
            self._model = model
            self._load_mode = "text"
            self._device = str(torch_device)
            self._requested_device = device

    def load(self, device: str) -> None:
        with self._op_lock:
            if self._model is not None and self._load_mode == "full" and self._requested_device == device:
                return
            if self.is_loaded:
                self.unload()

            from transformers import AutoModel, AutoProcessor

            torch_device, dtype = resolve_torch_device_and_dtype(device, self._precision)
            _logger.info("Loading %s (%s) on %s (dtype=%s)", self.model_id, self.repo_id, torch_device, dtype)
            processor: Any = None
            model: Any = None
            try:
                proc_kwargs: dict[str, Any] = {"cache_dir": self._cache_dir}
                if self._revision:
                    proc_kwargs["revision"] = self._revision
                processor = _from_pretrained_local_first(AutoProcessor, self.repo_id, **proc_kwargs)
                model = _from_pretrained_with_dtype(
                    AutoModel,
                    self.repo_id,
                    cache_dir=self._cache_dir,
                    dtype=dtype,
                    revision=self._revision,
                    use_safetensors=True,
                )
                model.to(torch_device)
                model.eval()
            except BaseException:
                del model
                del processor
                release_torch_cuda_cache()
                raise
            self._processor = processor
            self._model = model
            self._load_mode = "full"
            self._device = str(torch_device)
            self._requested_device = device

    def unload(self) -> None:
        with self._op_lock:
            if self._model is None and self._processor is None:
                return
            _logger.info("Unloading %s (%s) from %s", self.model_id, self._load_mode or "unknown", self._device)
            self._model = None
            self._processor = None
            self._load_mode = None
            self._device = None
            self._requested_device = None
            release_torch_cuda_cache()

    def encode_images(self, images: Sequence[Any], *, cancel_event: threading.Event | None = None) -> list[list[float]]:
        if not images:
            return []
        with self._op_lock:
            if self._model is None or self._processor is None or self._load_mode != "full":
                raise RuntimeError("siglip2 full vision encoder is not loaded; call load(device) first.")
            import torch

            device = next(self._model.parameters()).device
            dtype = next(self._model.parameters()).dtype
            chunk_size = CUDA_VISUAL_MICRO_BATCH if device.type == "cuda" else len(images)
            results: list[list[float]] = []
            for start in range(0, len(images), chunk_size):
                if cancel_event is not None and cancel_event.is_set():
                    raise JobCancelledError("siglip2 image encoding cancelled.")
                batch = list(images[start : start + chunk_size])
                inputs = self._processor(images=batch, return_tensors="pt")
                tensor_inputs = {
                    k: v.to(device=device, dtype=dtype if v.is_floating_point() else v.dtype)
                    for k, v in inputs.items()
                }
                with torch.inference_mode():
                    feats = _as_feature_tensor(self._model.get_image_features(**tensor_inputs)).float()
                    feats = torch.nn.functional.normalize(feats, p=2, dim=-1)
                    vectors = feats.cpu().tolist()
                results.extend(l2_normalize_batch(vectors, self.dim))
            return results

    def encode_text(self, texts: Sequence[str], *, cancel_event: threading.Event | None = None) -> list[list[float]]:
        if not texts:
            return []
        with self._op_lock:
            if self._model is None or self._processor is None:
                raise RuntimeError("siglip2 encoder is not loaded; call load(device) or load_text_only(device) first.")
            import torch

            device = next(self._model.parameters()).device
            chunk_size = CUDA_QUERY_TEXT_MICRO_BATCH if device.type == "cuda" else len(texts)
            results: list[list[float]] = []
            for start in range(0, len(texts), chunk_size):
                if cancel_event is not None and cancel_event.is_set():
                    raise JobCancelledError("siglip2 text encoding cancelled.")
                batch = list(texts[start : start + chunk_size])
                inputs = self._processor(
                    text=batch,
                    padding="max_length",
                    truncation=True,
                    max_length=64,
                    return_tensors="pt",
                )
                tensor_inputs = {k: v.to(device) for k, v in inputs.items()}
                with torch.inference_mode():
                    feats = _as_feature_tensor(self._model.get_text_features(**tensor_inputs)).float()
                    feats = torch.nn.functional.normalize(feats, p=2, dim=-1)
                    vectors = feats.cpu().tolist()
                results.extend(l2_normalize_batch(vectors, self.dim))
            return results

    def run(
        self,
        operation: str,
        payload: dict[str, Any],
        *,
        device: str,
        cancel_event: threading.Event,
    ) -> dict[str, Any]:
        del device
        if operation == "embed_image":
            vectors = self.encode_images(payload["images"], cancel_event=cancel_event)
        elif operation == "embed_image_text":
            vectors = self.encode_text(payload["texts"], cancel_event=cancel_event)
        else:
            raise ValueError(f"Unsupported operation {operation!r} for {self.model_id}.")
        return {"model": self.model_id, "dim": self.dim, "vectors": vectors}


class ClapEncoder:
    """Lazy-loading audio-text encoder (laion/clap-htsat-unfused, 512d)."""

    model_id: str = "clap"
    aliases: tuple[str, ...] = ("laion/clap-htsat-unfused",)
    capabilities: tuple[str, ...] = ("embed_audio", "embed_audio_text")
    co_resident_ops: tuple[str, ...] = ("embed_audio_text",)
    dim: int = AUDIO_EMBEDDING_DIM
    is_subprocess: bool = False

    def __init__(
        self,
        repo_id: str = "laion/clap-htsat-unfused",
        *,
        cache_dir: Path | None = None,
        precision: str | None = None,
        revision: str | None = None,
    ) -> None:
        self.repo_id = repo_id
        self._cache_dir = str(cache_dir) if cache_dir else None
        self._precision = precision
        self._revision = revision
        self._processor: Any = None
        self._model: Any = None
        self._load_mode: str | None = None
        self._device: str | None = None
        self._requested_device: str | None = None
        self._op_lock = threading.RLock()

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    @property
    def load_mode(self) -> str | None:
        return self._load_mode

    @property
    def loaded_device(self) -> str | None:
        return self._device

    @property
    def requested_device(self) -> str | None:
        return self._requested_device

    def load_text_only(self, device: str) -> None:
        with self._op_lock:
            if self._model is not None and self._load_mode == "text" and self._requested_device == device:
                return
            if self._model is not None:
                self.unload()

            from transformers import ClapModel, ClapProcessor

            torch_device, dtype = resolve_torch_device_and_dtype(device, self._precision)
            _logger.info("Loading %s text-only (%s) on %s (dtype=%s)", self.model_id, self.repo_id, torch_device, dtype)
            processor: Any = None
            model: Any = None
            try:
                proc_kwargs: dict[str, Any] = {"cache_dir": self._cache_dir}
                if self._revision:
                    proc_kwargs["revision"] = self._revision
                processor = _from_pretrained_local_first(ClapProcessor, self.repo_id, **proc_kwargs)
                model = _from_pretrained_with_dtype(
                    ClapModel, self.repo_id, cache_dir=self._cache_dir, dtype=dtype, revision=self._revision
                )
                # Drop audio tower weights on CPU before transferring text tower to VRAM.
                if hasattr(model, "audio_model"):
                    del model.audio_model
                if hasattr(model, "audio_projection"):
                    del model.audio_projection
                model.to(torch_device)
                model.eval()
            except BaseException:
                del model
                del processor
                release_torch_cuda_cache()
                raise
            self._processor = processor
            self._model = model
            self._load_mode = "text"
            self._device = str(torch_device)
            self._requested_device = device

    def load(self, device: str) -> None:
        with self._op_lock:
            if self._model is not None and self._load_mode == "full" and self._requested_device == device:
                return
            if self._model is not None:
                self.unload()

            from transformers import ClapModel, ClapProcessor

            torch_device, dtype = resolve_torch_device_and_dtype(device, self._precision)
            _logger.info("Loading %s (%s) on %s (dtype=%s)", self.model_id, self.repo_id, torch_device, dtype)
            processor: Any = None
            model: Any = None
            try:
                proc_kwargs: dict[str, Any] = {"cache_dir": self._cache_dir}
                if self._revision:
                    proc_kwargs["revision"] = self._revision
                processor = _from_pretrained_local_first(ClapProcessor, self.repo_id, **proc_kwargs)
                model = _from_pretrained_with_dtype(
                    ClapModel, self.repo_id, cache_dir=self._cache_dir, dtype=dtype, revision=self._revision
                )
                model.to(torch_device)
                model.eval()
            except BaseException:
                del model
                del processor
                release_torch_cuda_cache()
                raise
            self._processor = processor
            self._model = model
            self._load_mode = "full"
            self._device = str(torch_device)
            self._requested_device = device

    def unload(self) -> None:
        with self._op_lock:
            if self._model is None and self._processor is None:
                return
            _logger.info("Unloading %s (%s) from %s", self.model_id, self._load_mode or "unknown", self._device)
            self._model = None
            self._processor = None
            self._load_mode = None
            self._device = None
            self._requested_device = None
            release_torch_cuda_cache()

    def encode_audio(
        self,
        waveforms: Sequence[Any],
        *,
        sample_rate: int = 48_000,
        cancel_event: threading.Event | None = None,
    ) -> list[list[float]]:
        if not waveforms:
            return []
        with self._op_lock:
            if self._model is None or self._processor is None or self._load_mode != "full":
                raise RuntimeError("clap full audio encoder is not loaded; call load(device) first.")
            import torch

            device = next(self._model.parameters()).device
            dtype = next(self._model.parameters()).dtype
            chunk_size = CUDA_AUDIO_MICRO_BATCH if device.type == "cuda" else len(waveforms)
            results: list[list[float]] = []
            for start in range(0, len(waveforms), chunk_size):
                if cancel_event is not None and cancel_event.is_set():
                    raise JobCancelledError("clap audio encoding cancelled.")
                arrays = [np.asarray(w, dtype=np.float32) for w in waveforms[start : start + chunk_size]]
                # transformers v5 uses `audio=`, v4 used `audios=`.
                try:
                    inputs = self._processor(audio=arrays, sampling_rate=sample_rate, return_tensors="pt", padding=True)
                except TypeError:
                    inputs = self._processor(audios=arrays, sampling_rate=sample_rate, return_tensors="pt", padding=True)
                tensor_inputs = {
                    k: v.to(device=device, dtype=dtype if v.is_floating_point() else v.dtype)
                    for k, v in inputs.items()
                }
                with torch.inference_mode():
                    feats = _as_feature_tensor(self._model.get_audio_features(**tensor_inputs)).float()
                    feats = torch.nn.functional.normalize(feats, p=2, dim=-1)
                    vectors = feats.cpu().tolist()
                results.extend(l2_normalize_batch(vectors, self.dim))
            return results

    def encode_text(self, texts: Sequence[str], *, cancel_event: threading.Event | None = None) -> list[list[float]]:
        if not texts:
            return []
        with self._op_lock:
            if self._model is None or self._processor is None:
                raise RuntimeError("clap encoder is not loaded; call load(device) or load_text_only(device) first.")
            import torch

            device = next(self._model.parameters()).device
            chunk_size = CUDA_QUERY_TEXT_MICRO_BATCH if device.type == "cuda" else len(texts)
            results: list[list[float]] = []
            for start in range(0, len(texts), chunk_size):
                if cancel_event is not None and cancel_event.is_set():
                    raise JobCancelledError("clap text encoding cancelled.")
                batch = list(texts[start : start + chunk_size])
                inputs = self._processor(text=batch, return_tensors="pt", padding=True, truncation=True)
                tensor_inputs = {k: v.to(device) for k, v in inputs.items()}
                with torch.inference_mode():
                    feats = _as_feature_tensor(self._model.get_text_features(**tensor_inputs)).float()
                    feats = torch.nn.functional.normalize(feats, p=2, dim=-1)
                    vectors = feats.cpu().tolist()
                results.extend(l2_normalize_batch(vectors, self.dim))
            return results

    def run(
        self,
        operation: str,
        payload: dict[str, Any],
        *,
        device: str,
        cancel_event: threading.Event,
    ) -> dict[str, Any]:
        del device
        if operation == "embed_audio":
            vectors = self.encode_audio(
                payload["waveforms"],
                sample_rate=int(payload.get("sample_rate", 48_000)),
                cancel_event=cancel_event,
            )
        elif operation == "embed_audio_text":
            vectors = self.encode_text(payload["texts"], cancel_event=cancel_event)
        else:
            raise ValueError(f"Unsupported operation {operation!r} for {self.model_id}.")
        return {"model": self.model_id, "dim": self.dim, "vectors": vectors}
